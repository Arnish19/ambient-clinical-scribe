"""B6 fault injection. No database/model connections."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.domain.execution_recovery import (
    ExecutionKey, ExpectedAck, ExpectedStart, ObservationKind, PendingExecution,
    RecoveryStopProof, TransactionOutcome, TransactionSettlement, observe_record,
)
from app.domain.processing_intent import WorkerIdentity, WorkerLease
from app.domain.transcription_execution import ExecutionError
from app.repositories.processing_execution_repository import ExecutionCommands, ExecutionUnitOfWork, VERSION
from app.services.processing.execution_recovery import ExecutionRecovery, ExecutionStatusReader, StatusGrant
from tests.unit.test_attempt_execution import setup as fake_attempt

NOW = datetime(2026, 11, 20, tzinfo=timezone.utc)


def expectations():
    key = ExecutionKey(*(uuid4() for _ in range(4)))
    start = ExpectedStart(key, uuid4(), 'a' * 64, 'b' * 64, *(uuid4() for _ in range(4)))
    return start, ExpectedAck(key, 'c' * 64, 'd' * 64)


def execution(start, ack=None):
    return SimpleNamespace(
        id=start.key.execution_id, started_at=NOW,
        source_id=start.source_id, input_hash=start.input_hash,
        execution_policy_hash=start.execution_policy_hash,
        supervisor_instance_id=start.supervisor_instance_id, host_boot_id=start.host_boot_id,
        worker_session_id=start.worker_session_id, admission_id=start.admission_id,
        result_recorded_at=NOW if ack else None,
        candidate_content_hash=ack.content_hash if ack else None,
        candidate_binding_hash=ack.binding_hash if ack else None,
    )


def test_ack_observation_distinguishes_exact_conflicting_absent_and_incomplete():
    start, ack = expectations()
    recorded = execution(start, ack)
    assert observe_record(recorded, ack).recorded_at == NOW
    assert observe_record(recorded, replace(ack, binding_hash='f' * 64)).kind is ObservationKind.CONFLICT
    assert observe_record(None, ack).kind is ObservationKind.ABSENT
    assert observe_record(execution(start), ack).kind is ObservationKind.ABSENT
    recorded.candidate_content_hash = None
    assert observe_record(recorded, ack).kind is ObservationKind.INDETERMINATE
    assert ack.content_hash not in repr(ack)


class SnapshotTransaction:
    """Writer state can change while the reader retains its committed projection."""

    def __init__(self, row):
        self.row = row
        self.statements = []
        self.snapshots = 0
        self.active = False
        self.after_snapshot = lambda: None

    @contextmanager
    def transaction(self):
        assert not self.active
        self.active = True
        try:
            yield self
        finally:
            self.active = False

    def in_transaction(self):
        return self.active

    def in_nested_transaction(self):
        return False

    def execute(self, statement):
        assert self.active
        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.statements.append(sql)
        if sql.startswith('SET TRANSACTION'):
            assert sql == 'SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY'
            return None
        assert self.statements[-2].startswith('SET TRANSACTION')
        assert sql.startswith('SELECT') and 'FOR UPDATE' not in sql and 'FOR SHARE' not in sql
        self.snapshots += 1
        snapshot = SimpleNamespace(**vars(self.row))
        self.after_snapshot()
        return SimpleNamespace(one=lambda: snapshot)


def status_row(start, ack=None, *, absent=False):
    record = execution(start, ack)
    if absent:
        record.id = None
    return SimpleNamespace(
        **vars(record), authorized_attempt_id=start.key.attempt_id, revision=VERSION,
        replica=False, read_only='on', isolation='read committed',
    )


def status_reader(transaction):
    grant = StatusGrant(uuid4(), 1, monotonic() + 20)
    authorize = Mock(return_value=grant)
    reader = ExecutionStatusReader(transaction.transaction, authorize_status=authorize,
                                   require_transaction_policy=lambda: None)
    return reader, authorize


def test_status_reads_historical_ack_and_reauthorizes_without_a_write():
    start, ack = expectations()
    transaction = SnapshotTransaction(status_row(start, ack))
    reader, authorize = status_reader(transaction)
    actor = uuid4()
    for _ in range(2):
        result = reader.read_ack(actor, ack)
        assert result.kind is ObservationKind.COMMITTED and result.recorded_at == NOW
        assert set(vars(result)) == {'kind', 'recorded_at'}
    assert not transaction.active and transaction.snapshots == 2
    assert authorize.call_count == 4
    authorize.assert_called_with(actor, start.key.consultation_id, 'transcription.status')
    sql = transaction.statements[-1]
    for predicate in ('requester.active IS true', 'status_service.active IS true',
                      'consultation_grants.permission', 'audio_access_grants.permission',
                      'processing_attempts.consultation_id', 'processing_attempts.run_id',
                      'processing_attempt_executions.attempt_id'):
        assert predicate in sql
    for excluded in ('lease_expires_at', 'active_attempt_id', 'lease_token', 'transcript_head_id'):
        assert excluded not in sql
    assert ack.content_hash not in repr(result) and ack.content_hash not in sql


@pytest.mark.parametrize('failure', ['authorization', 'cross-scope', 'policy-revision', 'policy-audio',
                                     'not-readonly', 'isolation', 'replica', 'revision', 'driver'])
def test_status_fails_closed(failure):
    start, ack = expectations()
    transaction = SnapshotTransaction(status_row(start, ack))
    reader, authorize = status_reader(transaction)
    denied = ObservationKind.UNAVAILABLE
    if failure == 'authorization':
        authorize.return_value = None
    elif failure == 'cross-scope':
        transaction.row.authorized_attempt_id = uuid4()
    elif failure == 'policy-revision':
        authorize.side_effect = [authorize.return_value, replace(authorize.return_value, revision=2)]
    elif failure == 'policy-audio':
        authorize.side_effect = [authorize.return_value, replace(authorize.return_value, audio_id=uuid4())]
    else:
        denied = ObservationKind.INDETERMINATE
        if failure == 'driver':
            reader.transaction_factory = Mock(side_effect=RuntimeError('PRIVATE_DRIVER_DETAILS'))
        else:
            field, value = {'not-readonly': ('read_only', 'off'), 'isolation': ('isolation', 'serializable'),
                            'replica': ('replica', True), 'revision': ('revision', 'unexpected')}[failure]
            setattr(transaction.row, field, value)
    result = reader.read_ack(uuid4(), ack)
    assert result.kind is denied and result.recorded_at is None
    assert 'PRIVATE_DRIVER_DETAILS' not in repr(result)
    assert not transaction.active


def test_pending_commit_and_revocation_are_observed_on_subsequent_snapshots():
    start, ack = expectations()
    transaction = SnapshotTransaction(status_row(start))
    reader, _ = status_reader(transaction)
    actor = uuid4()
    transaction.after_snapshot = lambda: setattr(transaction, 'row', status_row(start, ack))
    assert reader.read_ack(actor, ack).kind is ObservationKind.ABSENT

    def revoke():
        transaction.row = status_row(start, ack)
        transaction.row.authorized_attempt_id = None

    transaction.after_snapshot = revoke
    assert reader.read_ack(actor, ack).kind is ObservationKind.COMMITTED
    assert reader.read_ack(actor, ack).kind is ObservationKind.UNAVAILABLE


def pending_operation(*, ack_sent):
    start, ack = expectations()
    key = start.key
    lease = WorkerLease(key.consultation_id, key.run_id, key.attempt_id,
                        WorkerIdentity(uuid4(), uuid4()), uuid4())
    return PendingExecution(uuid4(), lease, start, ack if ack_sent else None)


def recovery_case(pending, row):
    transaction = SnapshotTransaction(row)
    reader, _ = status_reader(transaction)
    maintenance = Mock()
    coordinator = ExecutionRecovery(
        reader, maintenance, submit=Mock(), settle=Mock(), submit_cleanup=lambda _, cleanup: cleanup(),
        verify_stop=Mock(return_value=monotonic() + 20),
        require_quarantined=Mock(return_value=None), release_admission=Mock(return_value=None),
    )
    return coordinator, maintenance, RecoveryStopProof(pending, object())


@pytest.mark.parametrize('ack_sent', [True, False], ids=['ack', 'start'])
@pytest.mark.parametrize('committed', [True, False], ids=['commit', 'rollback'])
def test_recovery_requires_exact_settlement_and_orders_cleanup_before_release(ack_sent, committed):
    pending = pending_operation(ack_sent=ack_sent)
    row = status_row(pending.start, pending.ack if committed else None, absent=not (committed or ack_sent))
    coordinator, maintenance, proof = recovery_case(pending, row)
    expected = TransactionOutcome.COMMITTED if committed else TransactionOutcome.ROLLED_BACK
    actor = uuid4()
    coordinator.settle.return_value = TransactionSettlement(replace(pending, operation_id=uuid4()), expected)
    assert not coordinator.recover(actor, pending, proof).released
    maintenance.recover_settled.assert_not_called()
    coordinator.release_admission.assert_not_called()
    if not committed:
        assert coordinator.recover(actor, pending, proof).outcome is TransactionOutcome.UNRESOLVED
    coordinator.settle.return_value = TransactionSettlement(pending, expected)
    order = []
    def recover(operation, outcome, attestation, check):
        assert (operation, outcome, attestation) == (pending, expected, proof)
        check()
        order.append('cleanup committed')

    maintenance.recover_settled.side_effect = recover
    coordinator.release_admission.side_effect = lambda *_: order.append('admission released')
    result = coordinator.recover(actor, pending, proof)
    assert result.outcome is expected and result.released
    assert order == ['cleanup committed', 'admission released']
    coordinator.submit.assert_not_called()


@pytest.mark.parametrize('failure', ['missing', 'session', 'boot', 'token', 'expired', 'revoked',
                                     'lost-cleanup-reply', 'release-unknown'])
def test_recovery_keeps_quarantine_on_proof_or_cleanup_uncertainty(failure):
    pending = pending_operation(ack_sent=True)
    coordinator, maintenance, proof = recovery_case(pending, status_row(pending.start, pending.ack))
    coordinator.settle.return_value = TransactionSettlement(pending, TransactionOutcome.COMMITTED)
    if failure == 'missing':
        proof = None
    elif failure in {'session', 'boot'}:
        field = 'worker_session_id' if failure == 'session' else 'host_boot_id'
        proof = replace(proof, operation=replace(pending, start=replace(pending.start, **{field: uuid4()})))
    elif failure == 'token':
        proof = replace(proof, operation=replace(pending, lease=replace(pending.lease, token=uuid4())))
    elif failure == 'expired':
        coordinator.verify_stop.return_value = monotonic() - 1
    elif failure == 'revoked':
        coordinator.verify_stop.side_effect = [monotonic() + 20, None]
    elif failure == 'lost-cleanup-reply':
        maintenance.recover_settled.side_effect = RuntimeError('unconfirmed commit')
    else:
        coordinator.release_admission.side_effect = RuntimeError('unconfirmed release')
    assert not coordinator.recover(uuid4(), pending, proof).released
    if failure not in {'revoked', 'lost-cleanup-reply', 'release-unknown'}:
        maintenance.recover_settled.assert_not_called()
    if failure != 'release-unknown':
        coordinator.release_admission.assert_not_called()
    coordinator.submit.assert_not_called()


def test_lost_cleanup_reply_requires_settlement_and_exact_cleanup_readback():
    pending = pending_operation(ack_sent=True)
    coordinator, maintenance, proof = recovery_case(pending, status_row(pending.start, pending.ack))
    coordinator.settle.return_value = TransactionSettlement(pending, TransactionOutcome.COMMITTED)
    cleanup_events = set()
    state = 'ready'

    def write_cleanup(operation, outcome, validated_proof, check):
        check()
        cleanup_events.add(operation.lease.attempt_id)

    def submit_cleanup(operation, cleanup):
        nonlocal state
        assert operation == pending
        if state == 'pending':
            raise TimeoutError()
        cleanup()
        if state == 'ready':
            state = 'pending'
            raise TimeoutError('lost cleanup reply')

    maintenance.recover_settled.side_effect = write_cleanup
    coordinator.submit_cleanup = submit_cleanup
    actor = uuid4()
    assert not coordinator.recover(actor, pending, proof).released
    assert not coordinator.recover(actor, pending, proof).released
    assert maintenance.recover_settled.call_count == 1
    coordinator.release_admission.assert_not_called()
    state = 'settled'
    assert coordinator.recover(actor, pending, proof).released
    assert cleanup_events == {pending.lease.attempt_id}
    coordinator.release_admission.assert_called_once_with(pending, proof)


def test_maintenance_rechecks_durable_identity_before_cleanup_and_owns_commit():
    pending = pending_operation(ack_sent=True)
    proof = RecoveryStopProof(pending, object())
    lease = pending.lease
    consultation = SimpleNamespace(id=lease.consultation_id)
    run = SimpleNamespace(id=lease.run_id, status='failed')
    attempt = SimpleNamespace(id=lease.attempt_id, worker_principal_id=lease.worker.principal_id,
                              worker_instance_id=lease.worker.instance_id, lease_token=lease.token,
                              finished_at=NOW)
    repo, auth = Mock(), Mock()
    repo.lock_run.return_value = consultation, run, None
    repo.session.scalar.return_value = attempt
    auth.maintenance.return_value = auth.stop_proof.return_value = None
    commands = ExecutionCommands(repo, auth, require_runtime=lambda *_: None, require_cleanup=lambda *_: None)
    trace = []

    @contextmanager
    def transaction():
        yield commands
        trace.append('committed')

    actor = uuid4()
    uow = ExecutionUnitOfWork(transaction, maintenance_actor=actor, require_transaction_policy=lambda: None)
    record = execution(pending.start, pending.ack)
    repo.execution.return_value = record
    check = lambda: None
    uow.recover_settled(pending, TransactionOutcome.COMMITTED, proof, check)
    assert trace == ['committed']
    auth.maintenance.assert_called_once_with(consultation, actor)
    repo.acknowledge_cleanup.assert_called_once_with(consultation, attempt.id, actor, 'supervised_stop')
    repo.flush.assert_not_called()  # Already terminal.
    repo.acknowledge_cleanup.reset_mock()
    record.worker_session_id = uuid4()
    with pytest.raises(ExecutionError, match='EXECUTION_OUTCOME_UNKNOWN'):
        uow.recover_settled(pending, TransactionOutcome.COMMITTED, proof, check)
    repo.acknowledge_cleanup.assert_not_called()
    assert trace == ['committed']


@pytest.mark.parametrize('drop_after', ['start', 'ack'])
def test_fake_provider_lost_commit_reply_uses_explicit_recovery(tmp_path, monkeypatch, drop_after):
    from app.services.transcript.asr_adapter import SupervisedFakeAdapter

    provider_calls = []
    original_transcribe = SupervisedFakeAdapter.transcribe

    def transcribe(adapter, *args, **kwargs):
        provider_calls.append(adapter.worker_session_id)
        return original_transcribe(adapter, *args, **kwargs)

    monkeypatch.setattr(SupervisedFakeAdapter, 'transcribe', transcribe)
    transaction = SnapshotTransaction(None)
    status, _ = status_reader(transaction)
    committed = {}
    maintenance = Mock()
    with fake_attempt(tmp_path) as (runner, uow, lease, admission, cancel, store):
        def submit(operation, invoke):
            result = invoke()  # The fake writer commits before the reply disappears.
            committed[operation.operation_id] = operation
            transaction.row = status_row(operation.start, operation.ack)
            if ('ack' if operation.ack is not None else 'start') == drop_after:
                raise TimeoutError('synthetic lost COMMIT reply')
            return result

        def settle(operation):
            if committed.get(operation.operation_id) == operation:
                return TransactionSettlement(operation, TransactionOutcome.COMMITTED)
            return None

        def require_quarantined(operation):
            assert admission.quarantined and operation.start.admission_id == admission.id

        def verify_stop(operation, proof):
            assert isinstance(proof, RecoveryStopProof) and store.closed
            return monotonic() + 20 if proof.evidence is local_stop else None

        recovery = ExecutionRecovery(
            status, maintenance, submit=submit, settle=settle, verify_stop=verify_stop,
            submit_cleanup=lambda _, cleanup: cleanup(),
            require_quarantined=require_quarantined, release_admission=lambda _, proof: admission.release(proof),
        )
        runner = type(runner)(uow, store, runner.profile, host_boot_id=runner.host_boot_id,
                              require_stop=runner.require_stop, recovery=recovery)
        with pytest.raises(ExecutionError, match='EXECUTION_OUTCOME_UNKNOWN'):
            with runner.run_attempt(lease, admission, cancel):
                pytest.fail('candidate delivered after lost reply')
        assert admission.quarantined and not admission.released and store.closed
        assert uow.finished is None and uow.calls.count('start') == 1
        assert len(provider_calls) == uow.calls.count('ack') == int(drop_after == 'ack')
        pending = runner._pending_recovery
        local_stop = runner._quarantine[-1]
        assert local_stop is not None
        with pytest.raises(ExecutionError, match='EXECUTION_OUTCOME_UNKNOWN'):
            runner.resolve_quarantine(local_stop)
        proof = RecoveryStopProof(pending, local_stop)

        # Reconnect with a new recovery coordinator and the same trusted ports.
        runner.recovery = ExecutionRecovery(
            status, maintenance, submit=Mock(), settle=settle, verify_stop=verify_stop,
            submit_cleanup=lambda _, cleanup: cleanup(),
            require_quarantined=require_quarantined, release_admission=lambda _, proof: admission.release(proof),
        )
        result = runner.recover_quarantine(uuid4(), proof)
        assert result.released and result.outcome is TransactionOutcome.COMMITTED
        assert admission.released and runner._pending_recovery is None
        assert len(provider_calls) == int(drop_after == 'ack')
        runner.recovery.submit.assert_not_called()
