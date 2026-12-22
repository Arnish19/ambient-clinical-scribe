"""B5 commit and inter-session verification; requires two explicit opt-ins."""
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from queue import Queue
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.database.models.v2.shared import AuditEvent, MutationReceipt, ReviewPrincipal
from app.domain.processing_intent import IntentRejected
from app.domain.transcription_execution import CandidateBinding, ExecutionError, build_candidate
from app.domain.transcript_persistence import build_machine_bundle
from app.services.transcript.asr_adapter import runtime_profile
from migrations.preflight import EXECUTION
from migrations.safety import engine_for, target_url, verify_connection
from migrations.workflow import run_migration
from tests.database import b5_committed_harness as harness
from tests.database.test_attempt_execution import (
    Attempt, AudioAccessGrant, Consultation, Execution, Run, Source,
    execution_commands, prepare_execution,
)
from tests.database.test_processing_intent import commands as older_commands
from tests.database.test_transcript_persistence import append
from tests.v2.test_transcript_persistence import context, transcript

pytestmark = pytest.mark.database


@pytest.fixture
def committed_execution_database(request):
    if not harness.approved(request.config.getoption("--run-database"), os.environ):
        pytest.skip("Separate B5 committed execution authorization required.")
    profile = runtime_profile()
    try:
        url = target_url(os.environ)
        engine = engine_for(url)
    except Exception:
        pytest.fail("B5 committed target configuration refused.", pytrace=False)
    try:
        with engine.connect() as owner:
            owner.detach()  # Physical close releases the session advisory lock.
            try:
                with owner.begin():
                    verify_connection(owner)
                    assert owner.get_isolation_level() == "READ COMMITTED"
                    if not owner.scalar(sa.text("SELECT pg_try_advisory_lock(21402,20)")):
                        pytest.fail("Migration advisory lock is already held.", pytrace=False)
                    harness.require_empty(harness.snapshot(owner), url.username)
                    run_migration(owner, os.environ, "upgrade", target=EXECUTION)
                    owned = harness.snapshot(owner)
                    harness.require_inventory(owned, url.username)
                    fixture = prepare_execution(owner, lease_age_seconds=getattr(request, "param", 0),
                                                profile=profile)
            except Exception:
                pytest.fail("B5 committed setup failed. Inspect the disposable catalog before retrying.", pytrace=False)
            try:
                yield engine, fixture
            finally:
                try:
                    with owner.begin():
                        verify_connection(owner)
                        harness.cleanup(owner, owned, url.username)
                    with owner.begin():
                        harness.require_empty(harness.snapshot(owner), url.username)
                except Exception:
                    pytest.fail("B5 cleanup refused, failed, or could not be verified. Inspect the disposable catalog.", pytrace=False)
    finally:
        engine.dispose()


@contextmanager
def commands(engine, fixture):
    request, _, _, _, profile, machine = fixture
    with harness.fresh_transaction(engine) as connection:
        verify_connection(connection)
        assert connection.get_isolation_level() == "READ COMMITTED"
        with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
            with session.begin():
                yield connection, execution_commands(session, request, machine, profile)


def start_execution(command, fixture, identity, supervision):
    _, _, lease, _, profile, _ = fixture
    return command.start(lease, identity, profile, supervision)[0]


def supervision_ids():
    return {name: uuid4() for name in (
        "supervisor_instance_id", "host_boot_id", "worker_session_id", "admission_id",
    )}


def started(engine, fixture):
    identity = uuid4()
    with commands(engine, fixture) as (_, command):
        start_execution(command, fixture, identity, supervision_ids())
    return identity


def candidate(command, fixture, identity, *, text="synthetic", source=None):
    request, rid, lease, manifest, profile, _ = fixture
    source = source if source is not None else manifest
    run = command.repo.session.get(Run, rid)
    binding = CandidateBinding(request.consultation_id, rid, lease.attempt_id, identity, source.id,
        run.request_hash, run.input_hash, profile.policy_hash(run.input_hash))
    return build_candidate(binding, source, profile, [dict(start="0", end="0.001", text=text)], "en")


def after_lock_wait(engine, fixture, winner, contender):
    """Hold the consultation lock until PostgreSQL confirms the contender is blocked."""
    request = fixture[0]
    pids = Queue(maxsize=1)

    def attempt():
        with commands(engine, fixture) as (connection, command):
            connection.execute(sa.text("SET LOCAL lock_timeout = '15s'"))
            pids.put(connection.scalar(sa.select(sa.func.pg_backend_pid())), timeout=2)
            return contender(command)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with commands(engine, fixture) as (blocker, command):
            blocker.execute(sa.select(Consultation.id).where(
                Consultation.id == request.consultation_id).with_for_update())
            owner_pid = blocker.scalar(sa.select(sa.func.pg_backend_pid()))
            future = pool.submit(attempt)
            waiter_pid = pids.get(timeout=5)
            deadline = monotonic() + 3
            while owner_pid not in blocker.scalar(sa.select(sa.func.pg_blocking_pids(waiter_pid))):
                assert monotonic() < deadline, "Contender did not reach the database lock."
                assert not future.done(), "Contender exited before establishing the lock wait."
                sleep(0.01)
            winner(blocker, command)
        return future.result(timeout=18)


def assert_db_rejection(error, *, state="23514", constraint=None, primary=None):
    assert error.value.orig.pgcode == state
    if constraint is not None:
        assert error.value.orig.diag.constraint_name == constraint
    if primary is not None:
        # V5 PL/pgSQL guards expose a fixed primary message, without a named constraint.
        assert error.value.orig.diag.message_primary == primary


@pytest.mark.parametrize("failure", ["phase-without-execution", "attempt-closure", "terminal-receipt"])
def test_deferred_integrity_fails_at_actual_commit(committed_execution_database, failure):
    engine, fixture = committed_execution_database
    request, rid, lease, _, _, machine = fixture
    if failure == "terminal-receipt":
        started(engine, fixture)
    expected_phase = "executing" if failure == "terminal-receipt" else "input_verified"
    completed_statements = False
    with pytest.raises(DBAPIError) as error:
        with commands(engine, fixture) as (connection, command):
            if failure == "phase-without-execution":
                connection.execute(sa.update(Run).where(Run.id == rid).values(phase="executing"))
            elif failure == "attempt-closure":
                connection.execute(sa.update(Run).where(Run.id == rid).values(attempt_count=2))
            else:
                c, r, a = command.repo.lock_run(request.consultation_id, rid)
                now = command.repo.now()
                a.state, a.finished_at, a.error_code = "failed", now, "EXECUTION_OUTCOME_UNKNOWN"
                command.repo.flush(a)
                command.repo.terminal(c, r, machine, "failed", "EXECUTION_OUTCOME_UNKNOWN", 409, now)
            completed_statements = True
    assert completed_statements
    assert_db_rejection(error, primary={
        "phase-without-execution": "Incomplete execution lifecycle",
        "attempt-closure": "Incomplete processing attempt set",
        "terminal-receipt": "Incomplete terminal processing history",
    }[failure])
    with commands(engine, fixture) as (connection, _):
        assert connection.execute(sa.select(Run.phase, Run.attempt_count, Run.terminal_receipt_id)
            .where(Run.id == rid)).one() == (expected_phase, 1, None)
        assert connection.scalar(sa.select(Attempt.state).where(Attempt.id == lease.attempt_id)) == "leased"
        assert connection.scalar(sa.select(sa.func.count()).select_from(MutationReceipt)) == 0


@pytest.mark.parametrize("case", ["different-start", "same-start", "wrong-token", "wrong-instance"])
def test_serialized_starts_enforce_one_execution_and_full_fence(committed_execution_database, case):
    engine, fixture = committed_execution_database
    lease = fixture[2]
    identity, supervision = uuid4(), supervision_ids()
    other_lease = lease
    if case == "wrong-token":
        other_lease = replace(lease, token=uuid4())
    elif case == "wrong-instance":
        other_lease = replace(lease, worker=replace(lease.worker, instance_id=uuid4()))
    other_id = uuid4() if case == "different-start" else identity

    def winner(_, command):
        assert start_execution(command, fixture, identity, supervision) == identity

    def contender(command):
        if case == "same-start":
            assert command.start(other_lease, other_id, fixture[4], supervision)[0] == identity
        else:
            code = "ACK_CONFLICT" if case == "different-start" else "STALE_LEASE"
            with pytest.raises(ExecutionError, match=code):
                command.start(other_lease, other_id, fixture[4], supervision)

    after_lock_wait(engine, fixture, winner, contender)
    with commands(engine, fixture) as (connection, _):
        assert connection.scalars(sa.select(Execution.id)).all() == [identity]


@pytest.mark.parametrize("same_digest", [True, False], ids=["same-digest", "conflicting-digest"])
def test_concurrent_ack_and_reconnect_replay(committed_execution_database, same_digest):
    engine, fixture = committed_execution_database
    lease = fixture[2]
    identity = started(engine, fixture)
    with commands(engine, fixture) as (_, command):
        original = candidate(command, fixture, identity)
        competing = original if same_digest else candidate(command, fixture, identity, text="different")
        baseline_counts = clinical_counts(command.repo.session.connection())

    def winner(_, command):
        command.acknowledge(lease, original)

    def contender(command):
        if same_digest:
            command.acknowledge(lease, competing)
        else:
            with pytest.raises(ExecutionError, match="ACK_CONFLICT"):
                command.acknowledge(lease, competing)

    after_lock_wait(engine, fixture, winner, contender)
    columns = sa.select(Execution.result_recorded_at, Execution.candidate_content_hash, Execution.candidate_binding_hash)
    with commands(engine, fixture) as (connection, command):
        recorded = connection.execute(columns).one()
        assert recorded[0] is not None
        assert recorded[1:] == (original.content_hash, original.binding_hash)
        command.acknowledge(lease, original)
    with commands(engine, fixture) as (connection, _):
        assert connection.execute(columns).one() == recorded
        assert clinical_counts(connection) == baseline_counts


def clinical_counts(connection):
    return tuple(connection.scalar(sa.text(f"SELECT count(*) FROM public.{name}")) for name in (
        "artifact_revisions", "transcript_segments", "audit_events", "mutation_receipts",
    ))


@pytest.mark.parametrize("cancel_first", [True, False], ids=["cancel-first", "ack-first"])
def test_cancel_and_ack_serialize(committed_execution_database, cancel_first):
    engine, fixture = committed_execution_database
    request, rid, lease, *_ = fixture
    identity = started(engine, fixture)
    with commands(engine, fixture) as (_, command):
        result = candidate(command, fixture, identity)

    def cancel(command):
        command.request_cancel(request.consultation_id, rid, request.requested_by)

    def winner(_, command):
        if cancel_first:
            cancel(command)
        else:
            command.acknowledge(lease, result)

    def contender(command):
        if cancel_first:
            with pytest.raises(ExecutionError, match="STALE_LEASE"):
                command.acknowledge(lease, result)
        else:
            cancel(command)

    after_lock_wait(engine, fixture, winner, contender)
    with commands(engine, fixture) as (connection, _):
        assert connection.scalar(sa.select(Run.phase)) == "cancelling"
        digest = connection.scalar(sa.select(Execution.candidate_binding_hash))
        assert digest == (None if cancel_first else result.binding_hash)


@pytest.mark.parametrize("committed_execution_database", [110], indirect=True)
@pytest.mark.parametrize("operation", ["start", "ack", "ack-replay"])
def test_lease_expiry_during_observed_database_lock_wait(committed_execution_database, operation):
    engine, fixture = committed_execution_database
    lease = fixture[2]
    identity = uuid4() if operation == "start" else started(engine, fixture)
    supervision = supervision_ids()
    with commands(engine, fixture) as (_, command):
        result = candidate(command, fixture, identity)
        if operation == "ack-replay":
            command.acknowledge(lease, result)

    def winner(blocker, command):
        remaining = blocker.scalar(sa.select(sa.extract("epoch",
            Attempt.lease_expires_at - sa.func.clock_timestamp())).where(Attempt.id == lease.attempt_id))
        assert 0 < remaining <= 10, "Wait must begin while the lease remains live."
        if operation == "ack":
            observed = command.observe(lease)
            assert observed.database_now < observed.lease_expires_at
        blocker.execute(sa.select(sa.func.pg_sleep(float(remaining) + 0.05)))
        assert blocker.scalar(sa.select(Attempt.lease_expires_at <= sa.func.clock_timestamp())
            .where(Attempt.id == lease.attempt_id))
        if operation == "ack":
            # Bypass the repository's fresh predicate to exercise the write-time
            # trigger separately from the contender's post-lock fence check.
            with pytest.raises(DBAPIError) as error, blocker.begin_nested():
                blocker.execute(sa.update(Execution).where(Execution.id == identity).values(
                    result_recorded_at=sa.func.clock_timestamp(),
                    candidate_content_hash=result.content_hash, candidate_binding_hash=result.binding_hash))
            assert_db_rejection(error, primary="Invalid execution scope or expired authority")

    def contender(command):
        with pytest.raises(ExecutionError, match="STALE_LEASE"):
            if operation == "start":
                start_execution(command, fixture, identity, supervision)
            else:
                command.acknowledge(lease, result)

    after_lock_wait(engine, fixture, winner, contender)
    with commands(engine, fixture) as (connection, _):
        assert connection.scalar(sa.select(sa.func.count()).select_from(Execution)) == (operation != "start")
        digest = connection.scalar(sa.select(Execution.candidate_binding_hash))
        assert digest == (result.binding_hash if operation == "ack-replay" else None)
    if operation != "start":
        assert_recovery(engine, fixture, identity, recorded=operation == "ack-replay")


def assert_recovery(engine, fixture, identity, *, recorded):
    request, rid, lease, manifest, _, machine = fixture
    cid = request.consultation_id
    code = "CANDIDATE_DISCARDED" if recorded else "EXECUTION_OUTCOME_UNKNOWN"
    with commands(engine, fixture) as (_, command):
        run = command.reconcile(cid, rid, machine)
        assert (run.status, run.terminal_code) == ("failed", code)
        terminal_ids = run.terminal_receipt_id, run.terminal_audit_id

    proof = SimpleNamespace(execution_id=identity)
    with commands(engine, fixture) as (_, command):
        assert command.repo.quarantined(cid)
        assert command.repo.session.get(Attempt, lease.attempt_id).state == "expired"
        with pytest.raises(ExecutionError, match="STALE_LEASE"):
            command.acknowledge(lease, candidate(command, fixture, identity))
        with pytest.raises(IntentRejected, match="POLICY_REQUIRED"):
            command.recover_stopped(lease, proof, machine)
        consultation, _, _ = command.repo.lock_run(cid)
        next_request = replace(request, key="synthetic-follow-up")
        next_run = command.repo.insert_intent(next_request, manifest,
            command.repo.source_for_consultation(cid), consultation)
        next_id = next_run.id
        with pytest.raises(IntentRejected, match="QUARANTINED"):
            command.claim(cid, next_id, lease.worker)

    def require_cleanup(candidate_lease, candidate_proof):
        if candidate_lease != lease or candidate_proof is not proof:
            raise IntentRejected("POLICY_REQUIRED")

    def require_stop(attempt, kind):
        if attempt.id != lease.attempt_id or kind != "supervised_stop":
            raise IntentRejected("POLICY_REQUIRED")

    with commands(engine, fixture) as (_, command):
        command.require_cleanup = require_cleanup
        command.auth.require_stop_proof = require_stop
        with pytest.raises(ExecutionError, match="STALE_LEASE"):
            command.recover_stopped(replace(lease, token=uuid4()), proof, machine)
        assert command.repo.quarantined(cid)

    # Synthetic proof is confined to these transactions. Acts on committed
    # metadata and exercises the external policy contract after reconnect.
    for _ in range(2):
        with commands(engine, fixture) as (_, command):
            command.require_cleanup = require_cleanup
            command.auth.require_stop_proof = require_stop
            command.recover_stopped(lease, proof, machine)

    with commands(engine, fixture) as (connection, command):
        assert not command.repo.quarantined(cid)
        run = command.repo.session.get(Run, rid)
        assert (run.terminal_receipt_id, run.terminal_audit_id) == terminal_ids
        assert run.active_attempt_id is None
        receipt = command.repo.session.get(MutationReceipt, terminal_ids[0])
        assert receipt.result_ids == {"run_id": str(rid)}
        assert receipt.status_code == (409 if recorded else 503)
        event = command.repo.session.get(AuditEvent, terminal_ids[1])
        assert (event.action, event.target_id) == ("processing.failed", rid)
        assert connection.scalar(sa.select(sa.func.count()).select_from(AuditEvent).where(
            AuditEvent.target_id == lease.attempt_id,
            AuditEvent.action == "processing.attempt.cleanup_confirmed")) == 1
        assert command.claim(cid, next_id, lease.worker).run_id == next_id

    for mutation in (
        sa.update(Run).where(Run.id == rid).values(terminal_code="PROVIDER_FAILED"),
        sa.update(MutationReceipt).where(MutationReceipt.id == terminal_ids[0]).values(status_code=409),
        sa.delete(AuditEvent).where(AuditEvent.id == terminal_ids[1]),
    ):
        with pytest.raises(DBAPIError) as error:
            with commands(engine, fixture) as (connection, _):
                connection.execute(mutation)
        assert_db_rejection(error)


@pytest.mark.parametrize("operation", ["start", "ack"])
@pytest.mark.parametrize("change", ["grant", "worker", "runtime-policy", "head"])
def test_authority_and_heads_are_rechecked_after_lock_wait(committed_execution_database, operation, change):
    engine, fixture = committed_execution_database
    request, rid, lease, manifest, _, machine = fixture
    cid = request.consultation_id
    identity = started(engine, fixture) if operation == "ack" else uuid4()
    supervision = supervision_ids()
    runtime_allowed = True
    with commands(engine, fixture) as (_, command):
        result = candidate(command, fixture, identity)
    bundle = build_machine_bundle(transcript(), revision=context(consultation_id=cid, principal_id=machine),
                                  source=manifest.descriptor.evidence)

    def winner(connection, _):
        nonlocal runtime_allowed
        if change == "grant":
            deleted = connection.execute(sa.delete(AudioAccessGrant).where(
                AudioAccessGrant.audio_id == request.audio_id,
                AudioAccessGrant.principal_id == request.requested_by))
            assert deleted.rowcount == 1
        elif change == "worker":
            connection.execute(sa.update(ReviewPrincipal).where(ReviewPrincipal.id == machine).values(active=False))
        elif change == "runtime-policy":
            runtime_allowed = False
        else:
            append(connection, bundle)
            connection.execute(sa.update(Consultation).where(Consultation.id == cid).values(
                transcript_head_id=bundle.revision.revision_id, version=2))

    def require_runtime(*_):
        if not runtime_allowed:
            raise IntentRejected("POLICY_REQUIRED")

    def contender(command):
        expected, code = {
            "grant": (IntentRejected, "FORBIDDEN"),
            "worker": (IntentRejected, "FORBIDDEN"),
            "runtime-policy": (IntentRejected, "POLICY_REQUIRED"),
            "head": (ExecutionError, "STALE_LEASE"),
        }[change]
        if change == "runtime-policy":
            command.require_runtime = require_runtime
        with pytest.raises(expected, match=code):
            if operation == "start":
                start_execution(command, fixture, identity, supervision)
            else:
                command.acknowledge(lease, result)

    after_lock_wait(engine, fixture, winner, contender)
    with commands(engine, fixture) as (connection, _):
        assert connection.scalar(sa.select(Run.phase).where(Run.id == rid)) == (
            "executing" if operation == "ack" else "input_verified")
        assert connection.scalar(sa.select(Execution.candidate_binding_hash)) is None


@pytest.mark.parametrize("change", ["source-id", "same-id-different-measurement"])
def test_stale_source_cannot_ack_and_registered_source_is_immutable(committed_execution_database, change):
    engine, fixture = committed_execution_database
    lease, manifest = fixture[2:4]
    identity = started(engine, fixture)
    with pytest.raises(DBAPIError) as error:
        with commands(engine, fixture) as (connection, _):
            connection.execute(sa.update(Source).where(Source.id == manifest.id).values(sha256="b" * 64))
    assert_db_rejection(error, primary="Immutable shared history")

    with commands(engine, fixture) as (connection, command):
        if change == "source-id":
            changed = replace(manifest, id=uuid4())
        else:
            changed = replace(manifest, descriptor=replace(manifest.descriptor,
                evidence=replace(manifest.descriptor.evidence, sha256="b" * 64)))
        stale = candidate(command, fixture, identity, source=changed)
        with pytest.raises(ExecutionError, match="SOURCE_MISMATCH"):
            command.acknowledge(lease, stale)
        assert connection.scalar(sa.select(Source.sha256)) == manifest.descriptor.evidence.sha256
        assert connection.scalar(sa.select(Execution.candidate_binding_hash)) is None
        command.acknowledge(lease, candidate(command, fixture, identity))


def test_committed_start_rejects_cross_consultation_source(committed_execution_database):
    engine, fixture = committed_execution_database
    request, rid, lease, manifest, profile, _ = fixture
    with commands(engine, fixture) as (connection, _):
        _, _, _, foreign_source, _, _ = prepare_execution(connection, profile=profile)
    identity = uuid4()
    supervision = supervision_ids()

    with pytest.raises(DBAPIError) as error:
        with commands(engine, fixture) as (connection, command):
            run = command.repo.session.get(Run, rid)
            connection.execute(Execution.__table__.insert().values(
                id=identity, attempt_id=lease.attempt_id, run_id=rid,
                consultation_id=request.consultation_id, source_id=foreign_source.id,
                input_hash=run.input_hash, execution_policy_hash=profile.policy_hash(run.input_hash),
                runtime_profile=profile.document(), started_at=sa.func.clock_timestamp(), **supervision))
    # The scope trigger rejects the cross-consultation row before FK enforcement.
    assert_db_rejection(error, primary="Invalid execution scope or expired authority")
    with commands(engine, fixture) as (connection, command):
        assert connection.scalar(sa.select(sa.func.count()).select_from(Execution)) == 0
        assert start_execution(command, fixture, identity, supervision) == identity
    with commands(engine, fixture) as (connection, _):
        assert connection.execute(sa.select(Execution.id, Execution.source_id)).one() == (
            identity, manifest.id)


def test_committed_execution_history_and_older_retry_path_are_guarded(committed_execution_database):
    engine, fixture = committed_execution_database
    request, rid, lease, _, _, machine = fixture
    identity = started(engine, fixture)
    with commands(engine, fixture) as (_, command):
        result = candidate(command, fixture, identity)

    # A permitted first result transition with incomplete hashes reaches the
    # named row-shape constraint. An intact ACK is the positive control.
    with pytest.raises(DBAPIError) as error:
        with commands(engine, fixture) as (connection, _):
            connection.execute(sa.update(Execution).where(Execution.id == identity)
                .values(result_recorded_at=sa.func.clock_timestamp()))
    assert_db_rejection(error, constraint="ck_execution_result")

    with commands(engine, fixture) as (_, command):
        with pytest.raises(IntentRejected, match="STALE_LEASE"):
            older_commands(command.repo.session, request, machine).release_retry(lease, cleanup_confirmed=True)
        command.acknowledge(lease, result)

    for mutation, primary in (
        (sa.update(Execution).where(Execution.id == identity).values(candidate_binding_hash="a" * 64),
         "Immutable execution metadata"),
        (sa.delete(Execution).where(Execution.id == identity), "Immutable shared history"),
        (sa.text("TRUNCATE public.processing_attempt_executions"), "Immutable shared history"),
    ):
        with pytest.raises(DBAPIError) as error:
            with commands(engine, fixture) as (connection, _):
                connection.execute(mutation)
        assert_db_rejection(error, primary=primary)

    with commands(engine, fixture) as (connection, _):
        assert connection.execute(sa.select(Execution.id, Execution.candidate_binding_hash)).one() == (
            identity, result.binding_hash)
        assert connection.execute(sa.select(Run.phase, Run.attempt_count).where(Run.id == rid)).one() == (
            "result_recorded", 1)
        assert connection.scalar(sa.select(Attempt.state).where(Attempt.id == lease.attempt_id)) == "leased"
