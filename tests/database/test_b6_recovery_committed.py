"""B6 committed and two-session verification. Requires separate B6 approval."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from threading import Event
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from app.database.models.v2.processing import ProcessingAttempt, ProcessingRun
from app.database.models.v2.processing_execution import ProcessingExecution
from app.database.models.v2.shared import AudioAccessGrant, AuditEvent, ReviewPrincipal
from app.domain.execution_recovery import (
    ObservationKind, PendingExecution, RecoveryStopProof, TransactionOutcome, TransactionSettlement,
)
from app.domain.processing_intent import CLEANUP_ACTION, IntentRejected
from app.domain.transcription_execution import ExecutionError
from app.repositories.processing_execution_repository import ExecutionUnitOfWork
from app.services.processing import attempt_execution
from app.services.processing.execution_recovery import ExecutionRecovery
from tests.database import b6_harness as harness
from tests.unit.test_audio_input_worker import pcm_wave

pytestmark = pytest.mark.database


@pytest.fixture
def committed_database(request):
    with harness.database(request, 'committed') as database:
        yield database


@contextmanager
def write(engine, fixture):
    with harness.fresh_transaction(engine) as connection, harness.commands(connection, fixture) as command:
        yield connection, command


def prepare(engine, fixture, *, acknowledge=True):
    with write(engine, fixture) as (connection, command):
        expected = harness.expected_start(connection, fixture)
        candidate, ack = harness.candidate(connection, fixture, expected)
        harness.start(command, fixture, expected)
        if acknowledge:
            command.acknowledge(fixture[2], candidate)
    return expected, candidate, ack


def snapshot(engine):
    with harness.fresh_transaction(engine) as connection:
        return harness.lifecycle(connection)


@pytest.mark.parametrize('operation', ['start', 'ack'])
def test_independent_reader_observes_only_committed_state(committed_database, operation):
    engine, fixture = committed_database
    actor = fixture[-1]
    reader_pids = []

    @contextmanager
    def reader_transaction():
        with harness.verified_connection(engine) as connection:
            with connection.begin():
                reader_pids.append(connection.scalar(sa.select(sa.func.pg_backend_pid())))
            with connection.begin():
                yield connection

    status = harness.reader(engine, fixture, transaction_factory=reader_transaction)
    expected = None
    if operation == 'ack':
        expected, candidate, ack = prepare(engine, fixture, acknowledge=False)
    with write(engine, fixture) as (writer, command):
        writer_pid = writer.scalar(sa.select(sa.func.pg_backend_pid()))
        if operation == 'start':
            expected = harness.expected_start(writer, fixture)
            harness.start(command, fixture, expected)
            observe = lambda: status.read_start(actor, expected)
        else:
            command.acknowledge(fixture[2], candidate)
            observe = lambda: status.read_ack(actor, ack)
        assert observe().kind is ObservationKind.ABSENT
        assert reader_pids[-1] != writer_pid
    before = snapshot(engine)
    observed = observe()
    assert observed.kind is ObservationKind.COMMITTED
    persisted = before[2][0]
    assert observed.recorded_at == (persisted.started_at if operation == 'start' else persisted.result_recorded_at)
    assert snapshot(engine) == before


@pytest.mark.parametrize('sql', [
    'INSERT INTO public.processing_runs (id) SELECT id FROM public.processing_runs WHERE false',
    'UPDATE public.processing_runs SET attempt_count = attempt_count WHERE false',
    'DELETE FROM public.processing_runs WHERE false',
    'SELECT id FROM public.processing_runs FOR UPDATE',
], ids=['insert', 'update', 'delete', 'row-lock'])
def test_server_read_only_denies_writes_and_row_locks(committed_database, sql):
    engine, fixture = committed_database
    _, _, ack = prepare(engine, fixture)
    before = snapshot(engine)
    with pytest.raises(DBAPIError) as raised, harness.fresh_transaction(engine) as connection:
        connection.execute(sa.text('SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY'))
        assert connection.scalar(sa.text('SHOW transaction_read_only')) == 'on'
        connection.execute(sa.text(sql))
    assert raised.value.orig.pgcode == '25006'
    observation = harness.reader(engine, fixture).read_ack(fixture[-1], ack)
    assert observation.kind is ObservationKind.COMMITTED
    assert set(vars(observation)) == {'kind', 'recorded_at'}
    for secret in (ack.content_hash, ack.binding_hash, str(fixture[2].token), 'B6_SYNTHETIC_PLAINTEXT_CANARY'):
        assert secret not in repr(observation)
    assert 'B6_SYNTHETIC_PLAINTEXT_CANARY' not in repr(before)
    assert snapshot(engine) == before


@pytest.mark.parametrize('revocation', ['requester', 'audio-grant'])
def test_revocation_committed_after_projection_applies_to_next_snapshot(committed_database, revocation):
    engine, fixture = committed_database
    request, _, _, _, _, actor = fixture
    _, _, ack = prepare(engine, fixture)
    materialized, continue_read = Event(), Event()

    class PausedProjection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, statement):
            result = self.connection.execute(statement)
            if getattr(statement, 'is_select', False):
                row = result.one()
                materialized.set()
                assert continue_read.wait(timeout=12), 'Reader was left waiting for the writer.'
                return SimpleNamespace(one=lambda: row)
            return result

    @contextmanager
    def transaction():
        with harness.fresh_transaction(engine) as connection:
            yield PausedProjection(connection)

    paused = harness.reader(engine, fixture, transaction_factory=transaction)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(paused.read_ack, actor, ack)
        try:
            assert materialized.wait(timeout=8), 'Read did not reach its server projection.'
            with harness.fresh_transaction(engine) as writer:
                if revocation == 'requester':
                    statement = sa.update(ReviewPrincipal).where(
                        ReviewPrincipal.id == request.requested_by).values(active=False)
                else:
                    statement = sa.delete(AudioAccessGrant).where(
                        AudioAccessGrant.audio_id == request.audio_id,
                        AudioAccessGrant.principal_id == request.requested_by,
                    )
                assert writer.execute(statement).rowcount == 1
        finally:
            continue_read.set()
        assert future.result(timeout=8).kind is ObservationKind.COMMITTED

    before = snapshot(engine)
    assert harness.reader(engine, fixture).read_ack(actor, ack).kind is ObservationKind.UNAVAILABLE
    assert snapshot(engine) == before


@pytest.mark.parametrize('committed_database', [110], indirect=True)
def test_exact_ack_status_after_expiry_and_terminalization(committed_database):
    engine, fixture = committed_database
    request, rid, lease, _, _, actor = fixture
    expected, candidate, ack = prepare(engine, fixture)
    with harness.fresh_transaction(engine) as connection:
        remaining = connection.scalar(sa.select(sa.extract('epoch',
            ProcessingAttempt.lease_expires_at - sa.func.clock_timestamp(),
        )).where(ProcessingAttempt.id == lease.attempt_id))
        assert remaining <= 10
        if remaining > 0:
            connection.execute(sa.select(sa.func.pg_sleep(float(remaining) + 0.01)))
        assert connection.scalar(sa.select(ProcessingAttempt.lease_expires_at <= sa.func.clock_timestamp())
                                 .where(ProcessingAttempt.id == lease.attempt_id))
    status = harness.reader(engine, fixture)
    before = snapshot(engine)
    historical = status.read_ack(actor, ack)
    assert historical.kind is ObservationKind.COMMITTED
    assert snapshot(engine) == before
    with pytest.raises(ExecutionError, match='STALE_LEASE'), write(engine, fixture) as (_, command):
        command.acknowledge(lease, candidate)
    with write(engine, fixture) as (_, command):
        closed = command.reconcile(request.consultation_id, rid, actor)
        assert closed.terminal_code == 'CANDIDATE_DISCARDED'
    terminal = snapshot(engine)
    assert terminal[0][0].active_attempt_id is None and terminal[1][0].finished_at is not None
    assert status.read_start(actor, expected).kind is ObservationKind.COMMITTED
    assert status.read_ack(actor, ack) == historical
    assert snapshot(engine) == terminal


def cleanup_events(connection, lease):
    return tuple(connection.scalars(sa.select(AuditEvent.id).where(
        AuditEvent.consultation_id == lease.consultation_id,
        AuditEvent.action == CLEANUP_ACTION, AuditEvent.target_type == 'processing_attempt',
        AuditEvent.target_id == lease.attempt_id,
    )))


def maintenance_uow(engine, fixture, authorize_proof):
    @contextmanager
    def transaction():
        with write(engine, fixture) as (_, command):
            command.require_cleanup = authorize_proof
            command.auth.require_stop_proof = lambda *_: None  # Explicit synthetic verification only.
            yield command

    return ExecutionUnitOfWork(transaction, maintenance_actor=fixture[-1],
                               require_transaction_policy=lambda: None)


def test_ack_rollback_requires_transaction_specific_settlement(committed_database):
    engine, fixture = committed_database
    expected, candidate, ack = prepare(engine, fixture, acknowledge=False)
    lease, actor = fixture[2], fixture[-1]
    pending = PendingExecution(uuid4(), lease, expected, ack)
    attestation = RecoveryStopProof(pending, object())

    class InjectedRollback(Exception):
        pass

    # The test owns this transaction and knows it never submitted COMMIT.
    with pytest.raises(InjectedRollback), write(engine, fixture) as (connection, command):
        original_xid = connection.scalar(sa.select(sa.func.txid_current()))
        command.acknowledge(lease, candidate)
        assert connection.scalar(sa.select(ProcessingExecution.result_recorded_at)) is not None
        raise InjectedRollback

    status = harness.reader(engine, fixture)
    assert status.read_ack(actor, ack).kind is ObservationKind.ABSENT
    evidence = {}
    held = [expected.admission_id]
    releases = []

    def settle(operation):
        if evidence.get(operation.operation_id) == (operation, original_xid):
            return TransactionSettlement(operation, TransactionOutcome.ROLLED_BACK)
        return None

    def verify_proof(operation, proof):
        if operation == pending and proof is attestation:
            return monotonic() + 10
        raise IntentRejected('POLICY_REQUIRED')

    def authorize_proof(owner, proof):
        assert owner == lease
        verify_proof(pending, proof)

    def release(operation, proof):
        verify_proof(operation, proof)
        with harness.fresh_transaction(engine) as connection:
            assert len(cleanup_events(connection, lease)) == 1
            assert connection.scalar(sa.select(ProcessingRun.terminal_code)) == 'EXECUTION_OUTCOME_UNKNOWN'
        releases.append(operation.start.admission_id)
        held.remove(operation.start.admission_id)

    def require_quarantined(operation):
        assert held == [operation.start.admission_id]

    recovery = ExecutionRecovery(
        status, maintenance_uow(engine, fixture, authorize_proof), submit=harness.deny_cleanup,
        settle=settle, submit_cleanup=lambda _, cleanup: cleanup(), verify_stop=verify_proof,
        require_quarantined=require_quarantined, release_admission=release,
    )
    before = snapshot(engine)
    assert recovery.recover(actor, pending, attestation).outcome is TransactionOutcome.UNRESOLVED
    evidence[pending.operation_id] = (pending, original_xid + 1)
    assert recovery.recover(actor, pending, attestation).outcome is TransactionOutcome.UNRESOLVED
    assert snapshot(engine) == before and held == [expected.admission_id] and not releases
    evidence[pending.operation_id] = (pending, original_xid)
    result = recovery.recover(actor, pending, attestation)
    assert result.outcome is TransactionOutcome.ROLLED_BACK and result.released
    assert status.read_ack(actor, ack).kind is ObservationKind.ABSENT
    assert not held and releases == [expected.admission_id]


@pytest.mark.parametrize('drop_after', ['start', 'ack'])
def test_lost_reply_recovers_without_redispatch_and_releases_after_durable_cleanup(
        committed_database, monkeypatch, drop_after):
    engine, fixture = committed_database
    _, _, lease, source, profile, actor = fixture
    dispatches, adapters, held, released = [], [], [], []
    pcm = pcm_wave()
    closed = False

    class SyntheticStore:
        @contextmanager
        def acquire(self, manifest, *, cancellation):
            nonlocal closed
            assert manifest.measurement() == source.measurement()
            try:
                yield SimpleNamespace(descriptor=source.descriptor, open_reader=lambda: BytesIO(pcm),
                                      reader_chunk_bytes=64)
            finally:
                closed = True

    class SyntheticAdapter:
        def __init__(self, chosen_profile):
            assert chosen_profile == profile
            self.supervisor_instance_id = uuid4()
            self.worker_session_id = uuid4()
            self.stopped = False
            adapters.append(self)

        def prepare(self, control):
            control.local()

        def close(self):
            self.stopped = True

        def transcribe(self, descriptor, reader, control, *, chunk_bytes):
            control.local()
            assert sha256(reader.read()).hexdigest() == descriptor.audio.evidence.sha256
            dispatches.append(descriptor.execution_id)
            return SimpleNamespace(segments=[{'start': '0', 'end': '0.001', 'text': 'B6_UNPUBLISHED'}],
                                   language='en')

    class Admission:
        id = uuid4()

        def require_valid(self):
            assert not held

        def release(self, proof):
            pytest.fail('B5 fallback attempted admission release during B6 recovery')

        def quarantine(self):
            held.append(self.id)

    monkeypatch.setattr(attempt_execution, 'SupervisedFakeAdapter', SyntheticAdapter)
    admission = Admission()
    committed, pending_operations = {}, []
    expose_settlement = False
    cleanup_reply = 'lose'
    attestation = None

    def submit(operation, invoke):
        result = invoke()  # ExecutionUnitOfWork has exited the real writer transaction.
        committed[operation.operation_id] = operation
        if ('ack' if operation.ack is not None else 'start') == drop_after:
            pending_operations.append(operation)
            raise TimeoutError('synthetic reply loss after committed transaction')
        return result

    def settle(operation):
        if expose_settlement and committed.get(operation.operation_id) == operation:
            return TransactionSettlement(operation, TransactionOutcome.COMMITTED)
        return None

    def verify_proof(operation, proof):
        evidence = proof.evidence
        if (proof is not attestation or proof.operation != operation or not closed or len(adapters) != 1
                or not adapters[0].stopped or evidence.worker_session_id != adapters[0].worker_session_id
                or evidence.supervisor_instance_id != adapters[0].supervisor_instance_id
                or evidence.host_boot_id != operation.start.host_boot_id
                or evidence.admission_id != admission.id or evidence.execution_id != operation.start.key.execution_id):
            raise IntentRejected('POLICY_REQUIRED')
        return monotonic() + 10

    def authorize_proof(owner, proof):
        assert owner == lease
        verify_proof(proof.operation, proof)

    def submit_cleanup(operation, cleanup):
        nonlocal cleanup_reply
        if cleanup_reply == 'unresolved':
            raise TimeoutError('synthetic cleanup transport has no confirmed settlement')
        cleanup()
        if cleanup_reply == 'lose':
            cleanup_reply = 'unresolved'
            raise TimeoutError('synthetic cleanup reply loss after commit')

    def require_quarantined(operation):
        assert held == [operation.start.admission_id] and not released

    def release(operation, proof):
        verify_proof(operation, proof)
        with harness.fresh_transaction(engine) as connection:
            assert len(cleanup_events(connection, lease)) == 1
            assert connection.scalar(sa.select(ProcessingAttempt.finished_at)) is not None
        released.append(operation.start.admission_id)

    uow = maintenance_uow(engine, fixture, authorize_proof)
    recovery = ExecutionRecovery(
        harness.reader(engine, fixture), uow, submit=submit, settle=settle,
        submit_cleanup=submit_cleanup, verify_stop=verify_proof,
        require_quarantined=require_quarantined, release_admission=release,
    )
    runner = attempt_execution.AttemptExecutionBoundary(
        uow, SyntheticStore(), profile, host_boot_id=uuid4(),
        require_stop=harness.deny_cleanup, recovery=recovery,
    )
    with pytest.raises(ExecutionError, match='EXECUTION_OUTCOME_UNKNOWN'):
        with runner.run_attempt(lease, admission, SimpleNamespace(is_cancelled=lambda: False)):
            pytest.fail('An uncertain original reply exposed a candidate.')
    assert held == [admission.id] and closed and adapters[0].stopped
    assert len(dispatches) == int(drop_after == 'ack') and not released
    pending, = pending_operations
    evidence = runner._quarantine[-1]
    assert evidence is not None
    attestation = RecoveryStopProof(pending, evidence)

    with pytest.raises(ExecutionError, match='EXECUTION_OUTCOME_UNKNOWN'):
        runner.resolve_quarantine(evidence)
    before = snapshot(engine)
    observed = runner.recover_quarantine(actor, attestation)
    assert observed.outcome is TransactionOutcome.COMMITTED and not observed.released
    assert snapshot(engine) == before
    expose_settlement = True
    for field in ('worker_session_id', 'host_boot_id'):
        wrong = replace(attestation, operation=replace(pending, start=replace(pending.start, **{field: uuid4()})))
        assert not runner.recover_quarantine(actor, wrong).released
    assert not runner.recover_quarantine(actor, replace(attestation, evidence=object())).released
    assert not runner.recover_quarantine(actor, None).released
    assert snapshot(engine) == before and not released

    result = runner.recover_quarantine(actor, attestation)
    assert not result.released
    committed_cleanup = snapshot(engine)
    assert committed_cleanup[0][0].terminal_code == (
        'CANDIDATE_DISCARDED' if drop_after == 'ack' else 'EXECUTION_OUTCOME_UNKNOWN')
    assert not runner.recover_quarantine(actor, attestation).released
    assert snapshot(engine) == committed_cleanup and not released
    cleanup_reply = 'settled'
    assert runner.recover_quarantine(actor, attestation).released
    assert snapshot(engine) == committed_cleanup
    assert released == [admission.id] and len(dispatches) == int(drop_after == 'ack')
