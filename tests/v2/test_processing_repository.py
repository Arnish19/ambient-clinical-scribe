"""Offline schema and SQL contracts; these do not prove PostgreSQL semantics."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.database.models.v2.processing import ProcessingRun, ProcessingAttempt, TranscriptionSource
from app.database.models.v2.shared import SHARED_TABLES
from app.repositories.processing_repository import SQLProcessingRepository
from app.domain.processing_intent import WorkerIdentity, WorkerLease, IntentRejected
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
import pytest

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def setup_run(**changes):
    values = dict(id=uuid4(), consultation_id=uuid4(), requested_by=uuid4(), source_id=uuid4(),
        status='running', phase='claimable', attempt_count=0, max_attempts=3,
        active_attempt_id=None, cancel_requested_at=None, retry_not_before=None,
        intent_deadline_at=NOW+timedelta(seconds=600), input_version=1, input_hash='b'*64,
        input_transcript_id=None, input_soap_id=None, input_icd_id=None,
        idempotency_key='one', request_hash='a'*64)
    run = SimpleNamespace(**(values | changes))
    c = SimpleNamespace(id=run.consultation_id, version=1, audio_id=uuid4(),
        transcript_head_id=None, soap_head_id=None, icd_head_id=None)
    worker = WorkerIdentity(uuid4(), uuid4())
    lease = WorkerLease(c.id, run.id, uuid4(), worker, uuid4())
    session = Mock()
    repo = SQLProcessingRepository(session)
    repo.now = lambda: NOW
    return repo, c, run, lease


def test_full_sql_fence_and_nullable_cancellation_branch():
    repo, _, _, lease = setup_run()
    sql = str(repo.fence_statement(lease, NOW).compile(dialect=postgresql.dialect()))
    for column in ('id', 'run_id', 'consultation_id', 'worker_principal_id',
                   'worker_instance_id', 'lease_token', 'state', 'finished_at',
                   'lease_expires_at', 'hard_deadline_at', 'last_heartbeat_at'):
        assert f'processing_attempts.{column}' in sql
    for column in ('active_attempt_id', 'status', 'phase', 'cancel_requested_at', 'intent_deadline_at'):
        assert f'processing_runs.{column}' in sql
    assert 'lease_expires_at >' in sql and 'cancel_requested_at IS NULL' in sql
    cancelled = str(repo.fence_statement(lease, NOW, cancelling=True).compile(dialect=postgresql.dialect()))
    assert 'cancel_requested_at IS NOT NULL' in cancelled
    assert 'cancelling' in str(repo.fence_statement(lease, NOW, cancelling=True).compile(
        dialect=postgresql.dialect(), compile_kwargs={'literal_binds': True}))


def test_failed_compare_and_swap_never_advertises_success_or_commits():
    repo, _, _, lease = setup_run()
    repo.session.execute.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(IntentRejected, match='STALE_LEASE'):
        repo.fenced_update(lease, NOW, {'last_heartbeat_at': NOW})
    repo.session.commit.assert_not_called()
    repo.session.rollback.assert_not_called()


@pytest.mark.parametrize('changes', [dict(status='failed'), dict(phase='input_verified'),
    dict(cancel_requested_at=NOW), dict(attempt_count=3), dict(intent_deadline_at=NOW),
    dict(retry_not_before=NOW+timedelta(seconds=1)), dict(input_version=2)])
def test_claim_ineligible_states_never_insert_attempt(changes):
    repo, c, run, lease = setup_run(**changes)
    with pytest.raises(IntentRejected, match='NOT_ELIGIBLE'):
        repo.claim(c, run, lease.worker)
    repo.session.add_all.assert_not_called()


def test_cleanup_uncertainty_blocks_new_claim_but_confirmed_cleanup_allows_it():
    repo, c, run, lease = setup_run()
    repo.quarantined = lambda cid: True
    with pytest.raises(IntentRejected, match='QUARANTINED'):
        repo.claim(c, run, lease.worker)
    assert run.attempt_count == 0
    repo.quarantined = lambda cid: False
    claimed = repo.claim(c, run, lease.worker)
    assert run.attempt_count == 1 and run.phase == 'input_verification'
    assert claimed.attempt_id == run.active_attempt_id and claimed.token != lease.token
    repo.session.commit.assert_not_called()


def test_heartbeat_caps_at_hard_deadline_and_rejects_backwards_clock():
    repo, _, _, lease = setup_run()
    a = SimpleNamespace(last_heartbeat_at=NOW, hard_deadline_at=NOW+timedelta(seconds=20))
    repo.fenced_update = Mock()
    repo.heartbeat(lease, a)
    assert repo.fenced_update.call_args.args[2]['lease_expires_at'] == a.hard_deadline_at
    a.last_heartbeat_at = NOW+timedelta(microseconds=1)
    with pytest.raises(IntentRejected, match='CLOCK_DISCONTINUITY'):
        repo.heartbeat(lease, a)


@pytest.mark.parametrize('count,expected', [(1,5), (2,30), (3,None)])
def test_safe_release_retry_budget_and_atomic_terminal_history(count, expected):
    repo, c, run, lease = setup_run(phase='input_verification', attempt_count=count, active_attempt_id=uuid4())
    repo.fenced_update = Mock()
    repo.release_retry(c, run, lease, cleanup_confirmed=True)
    if expected is None:
        assert run.status == 'failed' and run.terminal_code == 'RETRY_EXHAUSTED'
        assert run.terminal_receipt_id and run.terminal_audit_id
    else:
        assert run.status == 'running' and run.phase == 'retry_wait'
        assert run.retry_not_before == NOW+timedelta(seconds=expected)
    assert run.active_attempt_id is None
    repo.session.commit.assert_not_called()


def test_safe_release_requires_observed_cleanup():
    repo, c, run, lease = setup_run()
    with pytest.raises(IntentRejected, match='POLICY_REQUIRED'):
        repo.release_retry(c, run, lease, cleanup_confirmed=False)
    repo.session.execute.assert_not_called()


@pytest.mark.parametrize('claimed', [False, True])
def test_cancel_before_and_after_claim_is_idempotent(claimed):
    repo, c, run, lease = setup_run(active_attempt_id=uuid4() if claimed else None,
        phase='input_verification' if claimed else 'claimable')
    repo.request_cancel(c, run, lease.worker.principal_id)
    assert run.status == ('running' if claimed else 'cancelled')
    assert run.phase == ('cancelling' if claimed else 'terminal')
    calls = repo.session.add_all.call_count
    repo.request_cancel(c, run, lease.worker.principal_id)
    assert repo.session.add_all.call_count == calls


def test_expired_owner_is_terminalized_without_cleanup_confirmation():
    repo, c, run, lease = setup_run(phase='input_verified', attempt_count=1, active_attempt_id=uuid4())
    a = SimpleNamespace(lease_expires_at=NOW, hard_deadline_at=NOW+timedelta(seconds=60), state='leased')
    repo.acknowledge_cleanup = Mock()
    repo.reconcile(c, run, a, lease.worker.principal_id, requester_authorized=True)
    assert run.status == 'failed' and run.terminal_code == 'WORKER_LOST'
    assert a.state == 'expired' and a.finished_at == NOW
    repo.acknowledge_cleanup.assert_not_called()


@pytest.mark.parametrize('condition,expected', [('revoked','failed'), ('stale','superseded'), ('deadline','failed')])
def test_reconcile_handles_revocation_stale_inputs_and_deadlines(condition, expected):
    repo, c, run, lease = setup_run()
    if condition == 'stale':
        c.version += 1
    if condition == 'deadline':
        run.intent_deadline_at = NOW
    repo.reconcile(c, run, None, lease.worker.principal_id, requester_authorized=condition!='revoked')
    assert run.status == expected and run.terminal_consultation_version == c.version
    assert c.version == (2 if condition == 'stale' else 1)


@pytest.mark.parametrize('code,status', [('SOURCE_MISSING',409),('MALFORMED_AUDIO',422),
    ('UNSUPPORTED_AUDIO',415),('INPUT_TOO_LARGE',413),('CLEANUP_FAILED',503)])
def test_permanent_input_failure_preserves_cleanup_uncertainty(code,status):
    from app.domain.audio_input import AudioInputErrorCode
    repo,c,run,lease=setup_run(phase='input_verification',attempt_count=1,active_attempt_id=uuid4())
    repo.fenced_update=Mock()
    repo.acknowledge_cleanup=Mock()
    repo.fail_input(c,run,lease,AudioInputErrorCode(code),cleanup_confirmed=False)
    assert run.status=='failed' and run.terminal_code==code
    repo.acknowledge_cleanup.assert_not_called()
    receipts=[r for call in repo.session.add_all.call_args_list for r in call.args[0]
              if r.__class__.__name__=='MutationReceipt']
    assert len(receipts)==1 and receipts[0].status_code==status


def test_recovery_batch_is_bounded_and_does_not_claim_or_commit():
    repo,_,_,_=setup_run()
    repo.session.execute.return_value.tuples.return_value=[]
    assert repo.discover_recovery(limit=100)==()
    for value in (0,101,True):
        with pytest.raises(ValueError):
            repo.discover_recovery(limit=value)
    repo.session.add_all.assert_not_called()
    repo.session.commit.assert_not_called()


def test_processing_scope_and_foreign_keys():
    assert len(SHARED_TABLES) == 7
    for model in (ProcessingRun, ProcessingAttempt, TranscriptionSource):
        assert model.__table__.schema == "public"
        assert all(f.ondelete == "RESTRICT" for f in model.__table__.foreign_key_constraints)
    fks = {tuple(f.column_keys): tuple(e.target_fullname for e in f.elements)
           for f in ProcessingRun.__table__.foreign_key_constraints}
    assert fks['source_id', 'consultation_id'] == (
        'public.transcription_sources.id', 'public.transcription_sources.consultation_id')
    assert fks['active_attempt_id', 'id', 'consultation_id'] == (
        'public.processing_attempts.id', 'public.processing_attempts.run_id',
        'public.processing_attempts.consultation_id')


def test_active_uniqueness_is_partial_and_terminal_success_is_excluded():
    sql = '\n'.join(str(sa.schema.CreateIndex(i).compile(dialect=postgresql.dialect()))
                    for t in (ProcessingRun.__table__, ProcessingAttempt.__table__) for i in t.indexes)
    assert "UNIQUE INDEX uq_processing_active" in sql and "WHERE status = 'running'" in sql
    assert "UNIQUE INDEX uq_attempt_open" in sql and 'WHERE finished_at IS NULL' in sql
    checks = ' '.join(str(c.sqltext) for c in ProcessingRun.__table__.constraints
                      if isinstance(c, sa.CheckConstraint))
    assert 'succeeded' not in checks and 'cancelled' in checks
