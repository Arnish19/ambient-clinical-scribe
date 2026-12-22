"""Pure repository decision/SQL compilation and caller-owned UOW contracts."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from dataclasses import replace

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from app.domain.processing_intent import WorkerIdentity,WorkerLease,IntentRejected
from app.domain.transcription_execution import ExecutionError,build_candidate
from app.repositories.processing_execution_repository import (
    ExecutionCommands, ExecutionUnitOfWork, SQLExecutionRepository,
)
from tests.unit.test_transcription_execution import inputs


def repository_case():
    source,profile,binding=inputs()
    candidate=build_candidate(binding,source,profile,[],'en')
    repo=SQLExecutionRepository(Mock())
    record=SimpleNamespace(id=binding.execution_id,execution_policy_hash=binding.execution_policy_hash,
        runtime_profile=profile.document(),result_recorded_at=None)
    repo.execution=Mock(return_value=record);repo.check_fence=Mock();repo.flush=Mock()
    run=SimpleNamespace(id=binding.run_id,source_id=source.id,request_hash=binding.request_hash,
        input_hash=binding.input_hash,phase='executing')
    c=SimpleNamespace(id=source.consultation_id,audio_id=source.audio_id)
    measurements=source.measurement()
    measurements.pop('audio_id')  # The consultation owns the durable Audio ID.
    repo.session.scalar.return_value=SimpleNamespace(id=source.id,
        storage_namespace=source.storage_namespace,**measurements)
    attempt=SimpleNamespace(id=binding.attempt_id)
    lease=WorkerLease(c.id,run.id,attempt.id,WorkerIdentity(uuid4(),uuid4()),uuid4())
    return repo,record,run,c,attempt,lease,candidate


def test_ack_is_once_set_idempotent_and_flush_only(caplog):
    repo,record,run,c,attempt,lease,candidate=repository_case()
    text='SYNTHETIC_CANDIDATE_CONTENT_NEVER_PERSIST'
    segments=[dict(start='0',end='0.001',text=text)]
    candidate=build_candidate(candidate.binding,candidate.source,candidate.runtime,segments,'en')
    repo.now=Mock(return_value=object())
    repo.record_result(c,run,attempt,lease,candidate)
    assert run.phase=='result_recorded' and record.candidate_content_hash==candidate.content_hash
    assert record.candidate_binding_hash==candidate.binding_hash and repo.flush.call_count==2
    assert repo.flush.call_args_list[0].args==(record,) and repo.flush.call_args_list[1].args==(run,)
    assert text not in repr(vars(record)) and text not in repr(vars(run))
    assert text not in repr(repo.session.mock_calls) and text not in caplog.text
    repo.flush.reset_mock()
    # The transient snapshot UUID is intentionally excluded from durable binding.
    source=replace(candidate.source,descriptor=replace(candidate.source.descriptor,snapshot_id=uuid4()))
    replay=build_candidate(candidate.binding,source,candidate.runtime,segments,'en')
    assert repo.record_result(c,run,attempt,lease,replay) is record
    repo.flush.assert_not_called()
    repo.session.commit.assert_not_called();repo.session.rollback.assert_not_called()
    assert repo.check_fence.call_count==2


def test_conflicting_digest_ack_is_rejected_without_rewriting_history():
    repo,record,run,c,attempt,lease,candidate=repository_case()
    repo.now=Mock(return_value=object())
    repo.record_result(c,run,attempt,lease,candidate)
    second=build_candidate(candidate.binding,candidate.source,candidate.runtime,
        [dict(start='0',end='0.001',text='different synthetic')],'en')
    repo.flush.reset_mock()
    with pytest.raises(ExecutionError,match='ACK_CONFLICT'):
        repo.record_result(c,run,attempt,lease,second)
    repo.flush.assert_not_called()
    assert record.candidate_binding_hash==candidate.binding_hash


@pytest.mark.parametrize('field',['consultation_id','run_id','attempt_id','source_id','request_hash','input_hash'])
def test_ack_wrong_binding_fails_before_write(field):
    repo,record,run,c,attempt,lease,candidate=repository_case()
    binding=replace(candidate.binding,**{field:'0'*64 if field.endswith('hash') else uuid4()})
    # A changed field must have a valid recomputed digest; merely forging an old
    # hash is independently rejected by validate_candidate.
    with pytest.raises(ExecutionError,match='SOURCE_MISMATCH'):
        if field=='input_hash':
            binding=replace(binding,execution_policy_hash=candidate.runtime.policy_hash(binding.input_hash))
        changed=build_candidate(binding,candidate.source,candidate.runtime,[],'en')
        repo.record_result(c,run,attempt,lease,changed)
    repo.flush.assert_not_called()


@pytest.mark.parametrize('evidence,descriptor',[
    pytest.param({'sha256':'b'*64},{},id='different-sha256-same-source-and-length'),
    pytest.param({'byte_length':205},{},id='different-byte-count'),
    pytest.param({'duration_ms':11},{'sample_frames':88},id='different-duration'),
    pytest.param({'binding_origin':'synthetic-other'}, {}, id='different-binding-origin'),
    pytest.param({}, {'sample_frames':79}, id='different-frame-count-same-duration'),
    pytest.param({}, {'sample_rate_hz':8100}, id='different-sample-rate-same-duration'),
    pytest.param({}, {'sample_width_bytes':1}, id='different-sample-width'),
    pytest.param({}, {'channels':2,'sample_width_bytes':1}, id='different-channel-layout'),
])
def test_ack_rejects_rehashed_measurement_for_same_source(evidence,descriptor):
    repo,record,run,c,attempt,lease,original=repository_case()
    repo.now=Mock(return_value=object())
    source=original.source
    changed=replace(source,descriptor=replace(source.descriptor,
        evidence=replace(source.descriptor.evidence,**evidence),**descriptor))
    candidate=build_candidate(original.binding,changed,original.runtime,[],'en')
    assert candidate.binding==original.binding and candidate.binding_hash!=original.binding_hash

    with pytest.raises(ExecutionError,match='SOURCE_MISMATCH'):
        repo.record_result(c,run,attempt,lease,candidate)

    assert record.result_recorded_at is None and run.phase=='executing'
    assert not hasattr(record,'candidate_content_hash') and not hasattr(record,'candidate_binding_hash')
    repo.flush.assert_not_called()
    repo.now.assert_not_called()


@pytest.mark.parametrize('durable_field',['missing','id','storage_namespace','format_profile','duration_method','audio_id'])
def test_ack_fails_closed_when_durable_source_cannot_match(durable_field):
    repo,record,run,c,attempt,lease,candidate=repository_case()
    if durable_field=='missing':
        repo.session.scalar.return_value=None
    elif durable_field=='audio_id':
        c.audio_id=uuid4()
    else:
        setattr(repo.session.scalar.return_value,durable_field,uuid4() if durable_field=='id' else 'other')
    with pytest.raises(ExecutionError,match='SOURCE_MISMATCH'):
        repo.record_result(c,run,attempt,lease,candidate)
    assert record.result_recorded_at is None and run.phase=='executing'
    repo.flush.assert_not_called()


def test_ack_source_lookup_failure_leaves_transaction_recovery_to_caller():
    repo,record,run,c,attempt,lease,candidate=repository_case()
    repo.session.scalar.side_effect=OperationalError(None,None,RuntimeError('synthetic read failure'))
    with pytest.raises(OperationalError):
        repo.record_result(c,run,attempt,lease,candidate)
    assert record.result_recorded_at is None and run.phase=='executing'
    repo.flush.assert_not_called()
    repo.session.rollback.assert_not_called()


@pytest.mark.parametrize('denial',['revoked','cancelled','wrong-instance','wrong-token'])
def test_ack_authority_denial_takes_precedence_over_same_id_source_mismatch(denial):
    repo,record,run,c,attempt,lease,original=repository_case()
    run.options={}
    repo.require_schema=Mock()
    repo.lock_run=Mock(return_value=(c,run,attempt))
    repo.current_inputs=Mock(return_value=True)
    auth=Mock()
    auth.worker.return_value=None
    if denial=='revoked':
        auth.worker.side_effect=IntentRejected('FORBIDDEN')
    else:
        repo.session.scalar.side_effect=[repo.session.scalar.return_value,None]
        repo.check_fence=Mock(wraps=SQLExecutionRepository.check_fence.__get__(repo))
        if denial=='wrong-instance':
            lease=replace(lease,worker=replace(lease.worker,instance_id=uuid4()))
        elif denial=='wrong-token':
            lease=replace(lease,token=uuid4())
    source=original.source
    changed=replace(source,descriptor=replace(source.descriptor,
        evidence=replace(source.descriptor.evidence,sha256='b'*64)))
    candidate=build_candidate(original.binding,changed,original.runtime,[],'en')
    command=ExecutionCommands(repo,auth,require_runtime=lambda *_:None,require_cleanup=lambda *_:None)

    error,code=(IntentRejected,'FORBIDDEN') if denial=='revoked' else (ExecutionError,'STALE_LEASE')
    with pytest.raises(error,match=code):
        command.acknowledge(lease,candidate)

    if denial=='revoked':
        repo.session.scalar.assert_not_called()
    else:
        repo.check_fence.assert_called_once_with(lease,('executing','result_recorded'))
        predicate=repo.session.scalar.call_args.args[0].compile(dialect=postgresql.dialect())
        assert lease.token in predicate.params.values() and lease.worker.instance_id in predicate.params.values()
        assert 'cancel_requested_at IS NULL' in str(predicate)
    assert record.result_recorded_at is None and run.phase=='executing'
    repo.flush.assert_not_called()


def test_full_mutation_fence_uses_database_clock_not_cached_observation():
    repo,record,run,c,attempt,lease,candidate=repository_case()
    sql=str(repo.work_fence(lease,('executing','result_recorded')).compile(dialect=postgresql.dialect()))
    for column in ('worker_principal_id','worker_instance_id','lease_token','active_attempt_id',
                   'consultation_id','lease_expires_at','hard_deadline_at','intent_deadline_at',
                   'last_heartbeat_at','cancel_requested_at'):
        assert column in sql
    assert sql.count('clock_timestamp()')==4 and 'now()' not in sql
    assert 'cancel_requested_at IS NULL' in sql
    cancelling=str(repo.work_fence(lease,('cancelling',),cancelling=True).compile(dialect=postgresql.dialect()))
    assert 'cancel_requested_at IS NOT NULL' in cancelling


def test_uow_returns_only_after_caller_transaction_exit_and_requires_timeout_policy():
    calls=[];commands=Mock();commands.input_for.return_value=('immutable metadata',)
    @contextmanager
    def factory():
        calls.append('begin')
        try: yield commands
        except BaseException:
            calls.append('rollback');raise
        else: calls.append('commit-ack')
    def policy(): calls.append('bounded-policy')
    uow=ExecutionUnitOfWork(factory,maintenance_actor=uuid4(),require_transaction_policy=policy)
    assert uow.input_for('lease')==('immutable metadata',)
    assert calls==['bounded-policy','bounded-policy','begin','commit-ack']
    commands.input_for.side_effect=ExecutionError('STALE_LEASE')
    with pytest.raises(ExecutionError): uow.input_for('lease')
    assert calls[-1]=='rollback'
    with pytest.raises(IntentRejected):
        ExecutionUnitOfWork(factory,maintenance_actor=uuid4(),require_transaction_policy=lambda:False)


def test_schema_gate_refuses_unexpected_revision_before_work():
    repo=SQLExecutionRepository(Mock())
    repo.session.scalar.return_value='002b4_processing_intent'
    with pytest.raises(ExecutionError,match='POLICY_REQUIRED'): repo.require_schema()


def test_local_authority_uses_request_start_and_rejects_backward_database_time():
    from datetime import datetime,timedelta,timezone
    from app.domain.transcription_execution import LeaseObservation
    from app.services.processing.attempt_execution import _Control,_Flight
    import time
    now=datetime.now(timezone.utc);started=time.monotonic()
    observation=LeaseObservation(now,now+timedelta(seconds=20),now+timedelta(seconds=30),now+timedelta(seconds=40))
    assert observation.stop_at(started)==started+18
    admission=Mock();admission.require_valid.return_value=None
    cancellation=Mock();cancellation.is_cancelled.return_value=False
    control=_Control(Mock(),None,cancellation,_Flight(),admission)
    control.arm(observation,started)
    with pytest.raises(ExecutionError,match='EXECUTION_OUTCOME_UNKNOWN'):
        control.arm(replace(observation,database_now=now-timedelta(seconds=1)),started)


@pytest.mark.parametrize('cancelled,authorized,current,code,status,http',[
    (True,False,False,'CANCELLED','cancelled',409),
    (False,False,False,'AUTHORITY_REVOKED','failed',403),
    (False,True,False,'INPUT_SUPERSEDED','superseded',409),
    (False,True,True,'CANDIDATE_DISCARDED','failed',409),
])
def test_known_stop_preserves_stronger_outcome_and_recorded_ack(cancelled,authorized,current,code,status,http):
    repo,record,run,c,attempt,lease,candidate=repository_case()
    run.phase='result_recorded';run.cancel_requested_at=object() if cancelled else None
    repo.current_inputs=Mock(return_value=current);repo.now=Mock(return_value=object())
    repo.mutate_fence=Mock();repo.acknowledge_cleanup=Mock();repo.terminal=Mock()
    repo.finish_execution(c,run,attempt,lease,'EXECUTION_OUTCOME_UNKNOWN',cleanup_confirmed=True,
        requester_authorized=authorized)
    assert repo.terminal.call_args.args[3:6]==(status,code,http)
    assert repo.mutate_fence.call_args.args[2]['state']==status
    assert repo.mutate_fence.call_args.args[2]['error_code']==code


@pytest.mark.parametrize('code,operation',[('SOURCE_MISSING','fail_input'),('SOURCE_MISMATCH','fail_input'),
    ('CAPACITY_EXCEEDED','release_retry')])
def test_preexecution_failure_preserves_b4_contract_after_confirmed_absent_start(code,operation):
    commands=Mock();commands.locked.return_value=(Mock(),Mock(),Mock())
    commands.repo.execution.return_value=None;commands.require_cleanup.return_value=None
    @contextmanager
    def factory(): yield commands
    uow=ExecutionUnitOfWork(factory,maintenance_actor=uuid4(),require_transaction_policy=lambda:None)
    uow.finish('lease',code,'trusted-proof')
    getattr(commands,operation).assert_called_once()
    commands.recover_stopped.assert_not_called()
    commands.repo.finish_execution.assert_not_called()


def test_inherited_preexecution_fence_cannot_use_a_cached_past_time():
    from datetime import datetime,timezone
    repo,record,run,c,attempt,lease,candidate=repository_case()
    sql=str(repo.fence_statement(lease,datetime(2000,1,1,tzinfo=timezone.utc))
        .compile(dialect=postgresql.dialect()))
    assert sql.count('clock_timestamp()')==4 and '2000' not in sql
