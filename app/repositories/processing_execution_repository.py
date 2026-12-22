"""Flush-only execution coordination. No file/provider IO or independent commit."""
from datetime import timedelta

import sqlalchemy as sa

from app.database.models.v2.processing import ProcessingAttempt as Attempt,ProcessingRun as Run
from app.database.models.v2.processing_execution import ProcessingExecution as Execution
from app.domain.execution_recovery import ObservationKind, TransactionOutcome, observe_record
from app.domain.processing_intent import FrozenPolicy,checked_policy,IntentRejected
from app.domain.transcription_execution import ExecutionError,LeaseObservation,RuntimeProfile,require,validate_candidate,INPUT_FAILURES
from app.repositories.processing_repository import SQLProcessingRepository
from app.services.processing.intent_commands import IntentCommands

VERSION='002b5_attempt_execution'
LIVE=('input_verification','input_verified','executing','result_recorded')
OUTCOMES={'PROVIDER_FAILED':503,'PROVIDER_OUTPUT_INVALID':502,'EXECUTION_RUNTIME_MISMATCH':503,
    'EXECUTION_OUTCOME_UNKNOWN':503,'CANDIDATE_DISCARDED':409,'CLEANUP_FAILED':503,
    'DEADLINE_EXCEEDED':504,'CANCELLED':409}


class SQLExecutionRepository(SQLProcessingRepository):
    def fence_statement(self,lease,now,*,cancelling=False):
        # Inherited pre-execution operations remain restricted to their B4
        # phases, with a fresh mutation-clock predicate in this new repository.
        return super().fence_statement(lease,sa.func.clock_timestamp(),cancelling=cancelling)

    def require_schema(self):
        require(self.session.scalar(sa.text('SELECT version_num FROM public.alembic_version'))==VERSION,'POLICY_REQUIRED')

    def execution(self,cid,attempt_id,*,lock=False):
        statement=sa.select(Execution).where(Execution.consultation_id==cid,Execution.attempt_id==attempt_id)
        if lock: statement=statement.with_for_update()
        return self.session.scalar(statement.execution_options(populate_existing=True))

    def work_fence(self,lease,phases,*,cancelling=False):
        # Separate from the inherited pre-execution fence: release_retry and
        # fail_input must never acquire authority in execution phases.
        now=sa.func.clock_timestamp()
        return sa.update(Attempt).where(Attempt.id==lease.attempt_id,Attempt.run_id==lease.run_id,
            Attempt.consultation_id==lease.consultation_id,Attempt.worker_principal_id==lease.worker.principal_id,
            Attempt.worker_instance_id==lease.worker.instance_id,Attempt.lease_token==lease.token,
            Attempt.state=='leased',Attempt.finished_at.is_(None),Attempt.lease_expires_at>now,
            Attempt.hard_deadline_at>now,Attempt.last_heartbeat_at<=now,
            sa.exists(sa.select(Run.id).where(Run.id==lease.run_id,Run.consultation_id==lease.consultation_id,
                Run.active_attempt_id==lease.attempt_id,Run.status=='running',Run.phase.in_(phases),
                Run.intent_deadline_at>now,
                Run.cancel_requested_at.is_not(None) if cancelling else Run.cancel_requested_at.is_(None))))

    def check_fence(self,lease,phases,*,cancelling=False):
        statement=self.work_fence(lease,phases,cancelling=cancelling)
        require(self.session.scalar(sa.select(Attempt.id).where(statement.whereclause)) is not None,'STALE_LEASE')

    def mutate_fence(self,lease,phases,values,*,cancelling=False):
        result=self.session.execute(self.work_fence(lease,phases,cancelling=cancelling).values(**values)
            .returning(Attempt.id).execution_options(synchronize_session=False)).scalar_one_or_none()
        require(result is not None,'STALE_LEASE')
        self.session.flush()

    def observation(self,run,attempt):
        return LeaseObservation(self.now(),attempt.lease_expires_at,attempt.hard_deadline_at,run.intent_deadline_at)

    def begin_execution(self,c,run,attempt,lease,execution_id,profile,supervision):
        require(isinstance(profile,RuntimeProfile))
        existing=self.execution(c.id,attempt.id,lock=True)
        fields=dict(id=execution_id,attempt_id=attempt.id,run_id=run.id,consultation_id=c.id,
            source_id=run.source_id,input_hash=run.input_hash,execution_policy_hash=profile.policy_hash(run.input_hash),
            runtime_profile=profile.document(),**supervision)
        self.check_fence(lease,('input_verified','executing'))
        if existing is not None:
            require(all(getattr(existing,k)==v for k,v in fields.items()),'ACK_CONFLICT')
            return existing
        require(run.phase=='input_verified','STALE_LEASE')
        record=Execution(**fields,started_at=self.now())
        self.flush(record)
        run.phase='executing'
        self.flush(run)
        return record

    def record_result(self,c,run,attempt,lease,candidate):
        validate_candidate(candidate)
        record=self.execution(c.id,attempt.id,lock=True)
        require(record is not None and record.id==candidate.binding.execution_id,'STALE_LEASE')
        require(candidate.binding.consultation_id==c.id and candidate.binding.run_id==run.id
            and candidate.binding.attempt_id==attempt.id and candidate.binding.source_id==run.source_id
            and candidate.binding.request_hash==run.request_hash and candidate.binding.input_hash==run.input_hash
            and candidate.binding.execution_policy_hash==record.execution_policy_hash
            and candidate.runtime.document()==record.runtime_profile,'SOURCE_MISMATCH')
        # The consultation is locked and the retained source row is immutable.
        # Compare the durable measurement, excluding the transient snapshot ID.
        source = self.source_for_consultation(c.id)
        self.check_fence(lease,('executing','result_recorded'))
        require(source is not None and source.id == run.source_id
            and candidate.source.audio_id == c.audio_id
            and candidate.source.storage_namespace == source.storage_namespace
            and all(getattr(source, field) == value for field, value in candidate.source.measurement().items()
                    if field != 'audio_id'), 'SOURCE_MISMATCH')
        if record.result_recorded_at is not None:
            require(record.candidate_content_hash==candidate.content_hash and record.candidate_binding_hash==candidate.binding_hash,'ACK_CONFLICT')
            return record
        require(run.phase=='executing','STALE_LEASE')
        record.result_recorded_at=self.now()
        record.candidate_content_hash,record.candidate_binding_hash=candidate.content_hash,candidate.binding_hash
        self.flush(record)
        run.phase='result_recorded'
        self.flush(run)
        return record

    def finish_execution(self,c,run,attempt,lease,code,*,cleanup_confirmed,requester_authorized=True):
        require(code in OUTCOMES)
        require(type(cleanup_confirmed) is bool)
        require(not (code=='CLEANUP_FAILED' and cleanup_confirmed),'POLICY_REQUIRED')
        cancelling=run.cancel_requested_at is not None
        status='failed';http=OUTCOMES[code]
        if cancelling: status,code,http='cancelled','CANCELLED',409
        elif requester_authorized is False: code,http='AUTHORITY_REVOKED',403
        elif not self.current_inputs(c,run): status,code,http='superseded','INPUT_SUPERSEDED',409
        elif code=='EXECUTION_OUTCOME_UNKNOWN' and run.phase=='result_recorded':
            code,http='CANDIDATE_DISCARDED',409
        now=self.now()
        self.mutate_fence(lease,('cancelling',) if cancelling else ('executing','result_recorded'),
            dict(state=status,finished_at=now,error_code=code),cancelling=cancelling)
        if cleanup_confirmed: self.acknowledge_cleanup(c,attempt.id,lease.worker.principal_id,'owner_cleanup')
        return self.terminal(c,run,lease.worker.principal_id,status,code,http,now)

    def reconcile(self,c,run,attempt,actor,*,requester_authorized):
        record=self.execution(c.id,attempt.id,lock=True) if attempt is not None else None
        if record is None: return super().reconcile(c,run,attempt,actor,requester_authorized=requester_authorized)
        if run.status!='running': return run
        now=self.now()
        lost=now>=min(attempt.lease_expires_at,attempt.hard_deadline_at)
        expired=now>=run.intent_deadline_at
        stale=not self.current_inputs(c,run)
        if not (lost or expired or stale or requester_authorized is False): return run
        status='failed';code='CANDIDATE_DISCARDED' if record.result_recorded_at is not None else 'EXECUTION_OUTCOME_UNKNOWN';http=OUTCOMES[code]
        if run.cancel_requested_at is not None: status,code,http='cancelled','CANCELLED',409
        elif requester_authorized is False: code,http='AUTHORITY_REVOKED',403
        elif stale: status,code,http='superseded','INPUT_SUPERSEDED',409
        elif expired: code,http='DEADLINE_EXCEEDED',504
        attempt.state='expired' if lost else ('failed' if status=='failed' else status)
        attempt.finished_at,attempt.error_code=now,code
        self.flush(attempt)
        return self.terminal(c,run,actor,status,code,http,now)


class ExecutionCommands(IntentCommands):
    def __init__(self,repository,authorization,*,require_runtime,require_cleanup):
        super().__init__(repository,authorization)
        require(callable(require_runtime) and callable(require_cleanup),'POLICY_REQUIRED')
        self.require_runtime,self.require_cleanup=require_runtime,require_cleanup

    def locked(self,lease,*,stopping=False):
        self.repo.require_schema()
        c,r,a=self.repo.lock_run(lease.consultation_id,lease.run_id)
        # Execution row before principal locks is the extended shared lock order.
        self.repo.execution(c.id,lease.attempt_id,lock=True)
        checked_policy(self.auth.stop_owner if stopping else self.auth.worker,
            *((c,lease.worker) if stopping else (c,r,lease.worker)))
        require(a is not None and a.id==lease.attempt_id,'STALE_LEASE')
        if not stopping: require(self.repo.current_inputs(c,r),'STALE_LEASE')
        return c,r,a

    def observe(self,lease,*,renew=False):
        c,r,a=self.locked(lease)
        self.repo.check_fence(lease,LIVE)
        if renew:
            now=self.repo.now()
            self.repo.mutate_fence(lease,LIVE,dict(last_heartbeat_at=now,
                lease_expires_at=min(now+timedelta(seconds=120),a.hard_deadline_at)))
            self.repo.session.refresh(a)
        return self.repo.observation(r,a)

    def input_for(self,lease):
        c,r,a=self.locked(lease)
        self.repo.check_fence(lease,('input_verification','input_verified'))
        require(self.repo.execution(c.id,a.id) is None,'EXECUTION_OUTCOME_UNKNOWN')
        options=r.options
        policy=FrozenPolicy(options['policy_version'],options['provider'],options['model'],options['model_digest'],options['configuration'])
        return self.repo.source_manifest(c),policy,self.repo.observation(r,a),r.request_hash,r.input_hash

    def start(self,lease,execution_id,profile,supervision):
        c,r,a=self.locked(lease)
        checked_policy(self.require_runtime,profile,r.options)
        require(set(supervision)=={'supervisor_instance_id','host_boot_id','worker_session_id','admission_id'})
        record=self.repo.begin_execution(c,r,a,lease,execution_id,profile,supervision)
        return record.id,self.repo.observation(r,a)

    def acknowledge(self,lease,candidate):
        c,r,a=self.locked(lease)
        checked_policy(self.require_runtime,candidate.runtime,r.options)
        self.repo.record_result(c,r,a,lease,candidate)
        return self.repo.observation(r,a)

    def finish(self,lease,code,proof):
        c,r,a=self.locked(lease,stopping=True)
        checked_policy(self.require_cleanup,lease,proof)
        return self.repo.finish_execution(c,r,a,lease,code,cleanup_confirmed=True,
            requester_authorized=self.requester_authorized(c,r))

    def requester_authorized(self,c,r):
        try: checked_policy(self.auth.requester,c,r.requested_by)
        except IntentRejected as error:
            if error.code!='FORBIDDEN': raise
            return False
        return True

    def recover_stopped(self,lease,proof,maintenance_actor,*,check_recovery=None):
        self.repo.require_schema()
        c,r,_=self.repo.lock_run(lease.consultation_id,lease.run_id)
        a=self.repo.session.scalar(sa.select(Attempt).where(Attempt.id==lease.attempt_id,
            Attempt.run_id==r.id,Attempt.consultation_id==c.id).with_for_update()
            .execution_options(populate_existing=True))
        require(a is not None and (a.worker_principal_id,a.worker_instance_id,a.lease_token)==
            (lease.worker.principal_id,lease.worker.instance_id,lease.token),'STALE_LEASE')
        record=self.repo.execution(c.id,a.id,lock=True)
        checked_policy(self.auth.maintenance,c,maintenance_actor)
        checked_policy(self.require_cleanup,lease,proof)
        checked_policy(self.auth.stop_proof,a,'supervised_stop')
        if record is not None: require(record.id==proof.execution_id,'POLICY_REQUIRED')
        if check_recovery is not None: check_recovery(record)
        if r.status=='running':
            require(r.active_attempt_id==a.id and a.finished_at is None,'STALE_LEASE')
            status='failed'
            code='WORKER_LOST' if record is None else ('CANDIDATE_DISCARDED' if record.result_recorded_at else 'EXECUTION_OUTCOME_UNKNOWN')
            http=503 if code!='CANDIDATE_DISCARDED' else 409
            if r.cancel_requested_at is not None: status,code,http='cancelled','CANCELLED',409
            elif not self.requester_authorized(c,r): code,http='AUTHORITY_REVOKED',403
            elif not self.repo.current_inputs(c,r): status,code,http='superseded','INPUT_SUPERSEDED',409
            now=self.repo.now()
            if status=='failed' and code not in {'AUTHORITY_REVOKED'} and now>=r.intent_deadline_at:
                code,http='DEADLINE_EXCEEDED',504
            a.state='failed' if status=='failed' else status
            a.finished_at,a.error_code=now,code
            self.repo.flush(a)
            self.repo.terminal(c,r,maintenance_actor,status,code,http,now)
        require(a.finished_at is not None,'POLICY_REQUIRED')
        self.repo.acknowledge_cleanup(c,a.id,maintenance_actor,'supervised_stop')

    def recover_settled(self, pending, outcome, proof, require_valid_stop, maintenance_actor):
        require(proof.operation == pending, 'POLICY_REQUIRED')

        def check_recovery(record):
            checked_policy(require_valid_stop)
            start = observe_record(record, pending.start).kind
            if pending.ack is not None:
                require(start is ObservationKind.COMMITTED, 'EXECUTION_OUTCOME_UNKNOWN')
                observed = observe_record(record, pending.ack).kind
            else:
                observed = start
            if outcome is TransactionOutcome.COMMITTED:
                require(observed is ObservationKind.COMMITTED, 'EXECUTION_OUTCOME_UNKNOWN')
            else:
                require(outcome is TransactionOutcome.ROLLED_BACK and observed is ObservationKind.ABSENT,
                        'EXECUTION_OUTCOME_UNKNOWN')

        self.recover_stopped(pending.lease, proof, maintenance_actor, check_recovery=check_recovery)
        checked_policy(require_valid_stop)


class ExecutionUnitOfWork:
    """The caller supplies a context manager yielding ExecutionCommands.

    Its exit commits/rolls back the short transaction. There is no default
    session/engine, credentials, authorization, maintenance actor or commit.
    All return values leaving the context are immutable metadata, not ORM rows.
    """
    def __init__(self,transaction_factory,*,maintenance_actor,require_transaction_policy):
        require(callable(transaction_factory) and maintenance_actor is not None
            and callable(require_transaction_policy),'POLICY_REQUIRED')
        checked_policy(require_transaction_policy)
        self.factory,self.maintenance_actor=transaction_factory,maintenance_actor
        # Trusted composition must verify bounded connection/lock/statement and
        # transport timeouts. No engine/settings or production defaults exist.
        self.require_transaction_policy=require_transaction_policy

    def _run(self,name,*args,**kwargs):
        checked_policy(self.require_transaction_policy)
        with self.factory() as commands:
            return getattr(commands,name)(*args,**kwargs)

    def input_for(self,lease): return self._run('input_for',lease)
    def observe(self,lease,*,renew=False): return self._run('observe',lease,renew=renew)
    def mark(self,lease,source,verified):
        self._run('mark_input_verified',lease,source,verified)
    def start(self,lease,execution_id,profile,supervision): return self._run('start',lease,execution_id,profile,supervision)
    def acknowledge(self,lease,candidate): return self._run('acknowledge',lease,candidate)
    def finish(self,lease,code,proof):
        # Recovery with a trusted physical-stop proof also handles lease loss,
        # requester revocation and commit-ack uncertainty without impersonation.
        checked_policy(self.require_transaction_policy)
        with self.factory() as commands:
            try:
                c,r,a=commands.locked(lease,stopping=True)
                execution=commands.repo.execution(c.id,a.id)
                if execution is not None:
                    commands.finish(lease,code,proof)
                else:
                    checked_policy(commands.require_cleanup,lease,proof)
                    if code in INPUT_FAILURES|{'SOURCE_MISMATCH','DEADLINE_EXCEEDED'}:
                        from app.domain.audio_input import AudioInputErrorCode
                        commands.fail_input(lease,AudioInputErrorCode('SOURCE_BINDING_MISMATCH' if code=='SOURCE_MISMATCH' else code),
                            cleanup_confirmed=True)
                    elif code=='CAPACITY_EXCEEDED':
                        commands.release_retry(lease,cleanup_confirmed=True)
                    else:
                        commands.recover_stopped(lease,proof,self.maintenance_actor)
            except ExecutionError:
                # No uniqueness/DB errors are swallowed in an aborted transaction.
                # A stale current fence is resolved in a fresh maintenance UOW.
                raise
    def recover(self,lease,proof): self._run('recover_stopped',lease,proof,self.maintenance_actor)

    def recover_settled(self, pending, outcome, proof, require_valid_stop):
        self._run('recover_settled', pending, outcome, proof, require_valid_stop, self.maintenance_actor)
