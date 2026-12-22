"""Explicit fake-only attempt coordinator; not registered with V1 or a scheduler.

All UOW/admission/storage/stop policy comes from trusted composition. Database
work runs as one bounded in-flight control call; the physical watchdog never
waits on a blocked driver while an adapter is running.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from queue import Queue,Empty
from threading import Thread,RLock,Event,Lock,current_thread
import time
from uuid import UUID,uuid4

from app.domain.audio_input import AudioInputError
from app.domain.execution_recovery import ExecutionKey, ExpectedAck, ExpectedStart, PendingExecution
from app.domain.processing_intent import WorkerLease,SourceManifest,checked_policy
from app.domain.transcription_execution import (ExecutionError,ExecutionBudget,AdapterDescriptor,
    CandidateBinding,LeaseObservation,build_candidate,require,INPUT_FAILURES)
from app.services.transcript.asr_adapter import SupervisedFakeAdapter


def safe_error(error):
    if isinstance(error,ExecutionError): return ExecutionError(error.code)
    code=getattr(error,'code',None)
    if code in INPUT_FAILURES|{'CANCELLED','DEADLINE_EXCEEDED','CLEANUP_FAILED','CAPACITY_EXCEEDED','POLICY_REQUIRED','SOURCE_MISMATCH'}:
        return ExecutionError(str(code))
    if getattr(error,'code',None) in {'STALE_LEASE','FORBIDDEN','NOT_ELIGIBLE'}:
        return ExecutionError('STALE_LEASE')
    return ExecutionError('EXECUTION_OUTCOME_UNKNOWN')


@dataclass(frozen=True)
class StopEvidence:
    """Correlation only: the required trusted stop-policy port verifies facts."""
    execution_id: UUID
    supervisor_instance_id: UUID
    host_boot_id: UUID
    worker_session_id: UUID | None
    admission_id: UUID


class _Flight:
    def __init__(self):
        self.thread=None;self.queue=None;self.started=0;self.label=None

    @property
    def pending(self): return self.queue is not None

    def submit(self,label,function):
        require(not self.pending,'EXECUTION_OUTCOME_UNKNOWN')
        self.started=time.monotonic();self.label=label;self.queue=Queue(maxsize=1)
        queue=self.queue
        def call():
            try: result=(True,function())
            except BaseException as error: result=(False,safe_error(error))
            queue.put(result)
        self.thread=Thread(target=call,daemon=True,name='acs-execution-control')
        self.thread.start()

    def take(self):
        if not self.pending: return False,None
        try: ok,value=self.queue.get_nowait()
        except Empty: return False,None
        self.thread.join(timeout=0.05)
        require(not self.thread.is_alive(),'EXECUTION_OUTCOME_UNKNOWN')
        self.queue=None
        if not ok: raise value from None
        return True,value


class _TrackedInput:
    def __init__(self,manager):
        self.manager=manager;self.closed=False;self.failed=False

    def __enter__(self):
        try: return self.manager.__enter__()
        except BaseException as error:
            # No positive ownership-exit proof is inferred from failed entry.
            if isinstance(error,AudioInputError) and error.code.value!='CLEANUP_FAILED':
                # B3 guarantees cleanup before these typed failures escape.
                # The external stop verifier must still approve the proof.
                self.closed=True
            else: self.failed=True
            raise

    def __exit__(self,*args):
        try:
            result=self.manager.__exit__(*args)
            self.closed=True
            return result
        except BaseException:
            self.failed=True
            raise


class _Control:
    def __init__(self,port,lease,cancellation,flight,admission):
        self.port,self.lease,self.cancellation,self.flight,self.admission=port,lease,cancellation,flight,admission
        self.authority_until=0;self.work_until=float('inf')
        self.next_poll=0;self.next_renew=0
        self.error=None
        self.database_now=None

    def arm(self,observation,started):
        require(isinstance(observation,LeaseObservation))
        require(self.database_now is None or observation.database_now>=self.database_now,
            'EXECUTION_OUTCOME_UNKNOWN')
        self.authority_until=observation.stop_at(started)
        self.database_now=observation.database_now
        self.local()

    def local(self):
        checked_policy(self.admission.require_valid)
        try: value=self.cancellation.is_cancelled()
        except Exception: raise ExecutionError('POLICY_REQUIRED') from None
        require(type(value) is bool,'POLICY_REQUIRED')
        if value: raise ExecutionError('CANCELLED')
        if time.monotonic()>=min(self.authority_until,self.work_until):
            raise ExecutionError('DEADLINE_EXCEEDED')

    def checkpoint(self):
        try:
            self.local()
            now=time.monotonic()
            if self.flight.pending:
                started=self.flight.started
                done,value=self.flight.take()
                if done: self.arm(value,started)
                elif now-started>=2: raise ExecutionError('EXECUTION_OUTCOME_UNKNOWN')
            if not self.flight.pending and now>=self.next_poll:
                renew=now>=self.next_renew
                self.flight.submit('observe',lambda:self.port.observe(self.lease,renew=renew))
                self.next_poll=now+1
                if renew: self.next_renew=now+20
        except BaseException as error:
            self.error=safe_error(error)
            raise self.error from None

    def is_cancelled(self):
        try: self.checkpoint();return False
        except ExecutionError: return True


class CandidateHandle:
    def __init__(self,candidate,control):
        self._candidate=candidate;self._control=control;self._closed=False
        self._close_owner=None
        self._lock=RLock()

    @property
    def candidate(self):
        with self._lock:
            require(not self._closed,'CANDIDATE_CLOSED')
            if self._control.error is not None: raise self._control.error
            self._control.local()
            return self._candidate

    def close(self):
        with self._lock:
            self._closed=True;self._candidate=None
        if self._close_owner is not None: self._close_owner()

    def __repr__(self): return 'CandidateHandle(<redacted>)'


class AttemptExecutionBoundary:
    def __init__(self,uow,source_store,profile,*,host_boot_id,require_stop,recovery=None):
        require(uow is not None and source_store is not None and isinstance(host_boot_id,UUID)
            and callable(require_stop),'POLICY_REQUIRED')
        self.uow,self.store,self.profile=uow,source_store,profile
        self.host_boot_id,self.require_stop=host_boot_id,require_stop
        require(recovery is None or all(callable(getattr(recovery, name, None))
                    for name in ('submit', 'recover')), 'POLICY_REQUIRED')
        self.recovery = recovery
        self._pending_recovery = None
        self.supervisor_instance_id=uuid4()
        self._lock=RLock();self._busy=False;self._quarantine=None
        self._entry=Lock()

    def _call(self,flight,label,function,control=None,*,initial=False):
        # Drain the sole pending observation before any lifecycle write. No ORM
        # session is shared; the injected UOW creates/ends a transaction per call.
        while flight.pending:
            started=flight.started
            done,value=flight.take()
            if done:
                if control is not None: control.arm(value,started)
                break
            if control is not None: control.local()
            if time.monotonic()-started>=2: raise ExecutionError('EXECUTION_OUTCOME_UNKNOWN')
            time.sleep(0.01)
        flight.submit(label,function)
        started=flight.started
        while True:
            done,value=flight.take()
            if done: return value,started
            if control is not None: control.local()
            if time.monotonic()-started>=2: raise ExecutionError('EXECUTION_OUTCOME_UNKNOWN')
            time.sleep(0.01)

    @contextmanager
    def run_attempt(self,lease,admission,cancellation):
        # The owning thread keeps all resource contexts live and continues
        # control while the trusted consumer is idle inside its context.
        require(isinstance(lease,WorkerLease) and isinstance(getattr(admission,'id',None),UUID)
            and all(callable(getattr(admission,n,None)) for n in ('require_valid','release','quarantine')),
            'POLICY_REQUIRED')
        checked_policy(admission.require_valid)
        require(self._entry.acquire(blocking=False),'CAPACITY_EXCEEDED')
        ready=Queue(maxsize=1);done=Queue(maxsize=1);stop=Event()
        class Cancellation:
            def is_cancelled(self):
                value=cancellation.is_cancelled()
                require(type(value) is bool,'POLICY_REQUIRED')
                return stop.is_set() or value
        def own():
            delivered=False
            try:
                with self._owned_attempt(lease,admission,Cancellation()) as handle:
                    handle._close_owner=close_owner
                    ready.put((True,handle));delivered=True
                    while not stop.wait(0.02):
                        handle._control.checkpoint()
                done.put(None)
            except BaseException as error:
                safe=safe_error(error)
                if not delivered: ready.put((False,safe))
                done.put(safe)
        def close_owner():
            stop.set()
            if current_thread() is not owner:
                owner.join(timeout=5)
                if owner.is_alive():
                    checked_policy(admission.quarantine)
                    raise ExecutionError('CLEANUP_FAILED')
        owner=Thread(target=own,daemon=True,name='acs-execution-owner')
        try: owner.start()
        except RuntimeError:
            self._entry.release()
            checked_policy(admission.quarantine)
            raise ExecutionError('CAPACITY_EXCEEDED') from None
        try:
            try: ok,value=ready.get(timeout=70)
            except Empty:
                checked_policy(admission.quarantine)
                raise ExecutionError('EXECUTION_OUTCOME_UNKNOWN') from None
            if not ok: raise value
            yield value
        finally:
            stop.set()
            owner.join(timeout=5)
            if owner.is_alive():
                checked_policy(admission.quarantine)
                raise ExecutionError('CLEANUP_FAILED')
            self._entry.release()
            outcome=done.get_nowait()
            if outcome is not None: raise outcome

    @contextmanager
    def _owned_attempt(self,lease,admission,cancellation):
        require(isinstance(lease,WorkerLease),'POLICY_REQUIRED')
        require(isinstance(getattr(admission,'id',None),UUID) and all(callable(getattr(admission,n,None))
            for n in ('require_valid','release','quarantine')),'POLICY_REQUIRED')
        checked_policy(admission.require_valid)
        with self._lock:
            require(not self._busy and self._quarantine is None,'CAPACITY_EXCEEDED')
            self._busy=True
        execution_id=uuid4();flight=_Flight();adapter=None;handle=None
        started_execution=False;failure=None;success=False;tracker=None
        control=None;proof=None
        pending = None
        try:
            initial,request_started=self._call(flight,'input',lambda:self.uow.input_for(lease),initial=True)
            source,policy,observation,request_hash,input_hash=initial
            require(self.profile.matches(policy),'EXECUTION_RUNTIME_MISMATCH')
            control=_Control(self.uow,lease,cancellation,flight,admission)
            control.arm(observation,request_started)
            try:
                tracker=_TrackedInput(self.store.acquire(source,cancellation=control))
                with tracker as verified:
                    measured=SourceManifest(source.id,source.consultation_id,source.audio_id,verified.descriptor)
                    require(measured.measurement()==source.measurement(),'SOURCE_MISMATCH')
                    self._call(flight,'mark',lambda:self.uow.mark(lease,source,verified),control)
                    adapter=SupervisedFakeAdapter(self.profile)
                    adapter.prepare(control)
                    control.local()
                    supervision=dict(supervisor_instance_id=adapter.supervisor_instance_id,
                        host_boot_id=self.host_boot_id,worker_session_id=adapter.worker_session_id,admission_id=admission.id)
                    start_operation = lambda: self.uow.start(lease,execution_id,self.profile,supervision)
                    if self.recovery is not None:
                        key = ExecutionKey(lease.consultation_id, lease.run_id, lease.attempt_id, execution_id)
                        expected_start = ExpectedStart(key, source.id, input_hash,
                            self.profile.policy_hash(input_hash), **supervision)
                        pending = PendingExecution(uuid4(), lease, expected_start)
                    observed,call_started=self._call(flight,'start',
                        self._recovery_submission(pending, start_operation),control)
                    require(observed[0]==execution_id,'EXECUTION_OUTCOME_UNKNOWN')
                    control.arm(observed[1],call_started)
                    pending = None
                    started_execution=True
                    control.work_until=min(time.monotonic()+30,control.authority_until)
                    descriptor=AdapterDescriptor(execution_id,verified.descriptor,self.profile,
                        ExecutionBudget(control.work_until,**dict(self.profile.limits)))
                    with verified.open_reader() as reader:
                        raw=adapter.transcribe(descriptor,reader,control,chunk_bytes=verified.reader_chunk_bytes)
                    control.checkpoint()
                    binding=CandidateBinding(lease.consultation_id,lease.run_id,lease.attempt_id,execution_id,
                        source.id,request_hash,input_hash,self.profile.policy_hash(input_hash))
                    candidate=build_candidate(binding,source,self.profile,raw.segments,raw.language)
                    control.local()
                    if self.recovery is not None:
                        expected_ack = ExpectedAck(key, candidate.content_hash, candidate.binding_hash)
                        pending = PendingExecution(uuid4(), lease, expected_start, expected_ack)
                    obs,call_started=self._call(flight,'ack',self._recovery_submission(
                        pending, lambda:self.uow.acknowledge(lease,candidate)),control)
                    control.arm(obs,call_started)
                    pending = None
                    control.work_until=min(time.monotonic()+30,control.authority_until)
                    handle=CandidateHandle(candidate,control)
                    success=True
                    yield handle
            finally:
                # Set only after normal return from every owner context. An
                # exception during owner exit keeps proof unavailable below.
                pass
        except BaseException as error:
            failure=control.error if control is not None and control.error is not None else safe_error(error)
            raise failure from None
        finally:
            if handle is not None: handle.close()
            # Do not retain raw/candidate plaintext through a failure traceback.
            candidate=None;raw=None
            cleanup_failed=False
            if adapter is not None:
                try: adapter.close()
                except BaseException: cleanup_failed=True
            # For exceptions in the body the owner context can still have closed
            # cleanly, but absence of positive exit evidence remains conservative.
            if tracker is not None and tracker.closed and not cleanup_failed and (adapter is None or adapter.stopped):
                proof=StopEvidence(execution_id,adapter.supervisor_instance_id if adapter is not None else self.supervisor_instance_id,
                    self.host_boot_id,adapter.worker_session_id if adapter is not None else None,admission.id)
            finalized=False
            try:
                if proof is not None and pending is None:
                    checked_policy(self.require_stop,lease,proof)
                    code='CANDIDATE_DISCARDED' if success and (failure is None or failure.code=='EXECUTION_OUTCOME_UNKNOWN') else (
                        failure.code if failure is not None else 'PROVIDER_FAILED')
                    if code not in INPUT_FAILURES|{'PROVIDER_FAILED','PROVIDER_OUTPUT_INVALID','EXECUTION_RUNTIME_MISMATCH',
                                    'CANDIDATE_DISCARDED','CLEANUP_FAILED','DEADLINE_EXCEEDED','CANCELLED','CAPACITY_EXCEEDED','SOURCE_MISMATCH'}:
                        code='EXECUTION_OUTCOME_UNKNOWN'
                    self._call(flight,'finish',lambda:self.uow.finish(lease,code,proof),initial=True)
                    checked_policy(admission.release,proof)
                    finalized=True
            except BaseException:
                finalized=False
            with self._lock:
                self._busy=False
                if not finalized:
                    self._quarantine=(lease,execution_id,admission,adapter,flight,proof)
                    self._pending_recovery = pending
            if not finalized:
                checked_policy(admission.quarantine)
                if failure is None or cleanup_failed or (tracker is not None and tracker.failed):
                    raise ExecutionError('CLEANUP_FAILED')

    def _recovery_submission(self, pending, operation):
        if pending is None:
            return operation

        def submit():
            submitted = completed = False
            result = None

            def invoke():
                nonlocal submitted, completed, result
                require(not submitted, 'EXECUTION_OUTCOME_UNKNOWN')
                submitted = True
                result = operation()
                completed = True
                return result

            self.recovery.submit(pending, invoke)
            require(completed, 'EXECUTION_OUTCOME_UNKNOWN')
            return result

        return submit

    def resolve_quarantine(self,proof):
        with self._lock:
            require(not self._busy and self._quarantine is not None,'POLICY_REQUIRED')
            require(self._pending_recovery is None, 'EXECUTION_OUTCOME_UNKNOWN')
            lease,execution_id,admission,adapter,flight,_=self._quarantine
            require(not flight.pending or (flight.thread is not None and not flight.thread.is_alive()),'EXECUTION_OUTCOME_UNKNOWN')
            checked_policy(self.require_stop,lease,proof)
            require(proof.execution_id==execution_id and proof.admission_id==admission.id,'POLICY_REQUIRED')
            self._busy=True
        try:
            if flight.pending:
                try: flight.take()
                except ExecutionError: pass
            self._call(flight,'recover',lambda:self.uow.recover(lease,proof),initial=True)
            checked_policy(admission.release,proof)
            with self._lock: self._quarantine=None
        finally:
            with self._lock: self._busy=False

    def recover_quarantine(self, actor, proof):
        with self._lock:
            pending = self._pending_recovery
            require(not self._busy and pending is not None, 'POLICY_REQUIRED')
            self._busy = True
        try:
            result = self.recovery.recover(actor, pending, proof)
            if result.released:
                with self._lock:
                    self._quarantine = self._pending_recovery = None
            return result
        finally:
            with self._lock:
                self._busy = False
