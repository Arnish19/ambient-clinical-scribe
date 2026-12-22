"""Owning supervisor tests: fake transactions/providers, synthetic sealed audio."""
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
from threading import Event
import time
from uuid import uuid4
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session, make_transient_to_detached

from app.domain.processing_intent import FrozenPolicy,SourceManifest,WorkerIdentity,WorkerLease
from app.domain.transcription_execution import ExecutionError,LeaseObservation,validate_candidate
from app.services.audio.verified_input import LinuxAudioInputBoundary
from app.services.processing.attempt_execution import AttemptExecutionBoundary
from app.services.transcript.asr_adapter import runtime_profile
from tests.database import test_attempt_execution as database_cases
from tests.unit.test_verified_audio_input import stored,Token


def test_running_fixture_yields_run_id_after_session_closes(monkeypatch):
    consultation_id, human_id, machine_id, audio_id, run_id = (uuid4() for _ in range(5))
    connection = Mock()
    connection.scalar.return_value = audio_id
    run = database_cases.Run(id=run_id)
    make_transient_to_detached(run)

    # Attach the mapped run without SQL so the real Session expires and detaches it.
    with Session() as session:
        attached_run = session.merge(run, load=False)
        repository = Mock()
        repository.lock_run.return_value = (None, None, None)
        repository.insert_intent.return_value = attached_run
        command = Mock()
        command.claim.side_effect = lambda cid, rid, worker: WorkerLease(
            cid, rid, uuid4(), worker, uuid4()
        )
        monkeypatch.setattr(database_cases, "Session", lambda **kwargs: session)
        monkeypatch.setattr(database_cases, "seed", lambda _: (consultation_id, human_id, machine_id))
        monkeypatch.setattr(database_cases, "SQLExecutionRepository", lambda _: repository)
        monkeypatch.setattr(database_cases, "base_commands", Mock())
        monkeypatch.setattr(database_cases, "ExecutionCommands", lambda *args, **kwargs: command)

        fixture = database_cases.running.__wrapped__(connection)
        yielded_connection, _, yielded_run_id, lease, *_ = next(fixture)
        assert yielded_connection is connection
        assert yielded_run_id == lease.run_id == run_id
        state = sa.inspect(attached_run)
        assert state.detached
        assert "id" in state.expired_attributes
        with pytest.raises(StopIteration):
            next(fixture)


class Admission:
    def __init__(self): self.id=uuid4();self.released=False;self.quarantined=False
    def require_valid(self): pass
    def release(self,proof): self.released=True
    def quarantine(self): self.quarantined=True


class Cancellation:
    def __init__(self): self.event=Event()
    def is_cancelled(self): return self.event.is_set()


class Uow:
    def __init__(self,source,profile,lease):
        self.source,self.profile,self.lease=source,profile,lease
        self.calls=[];self.started=None;self.ack=None;self.finished=None
        self.expires=datetime.now(timezone.utc)+timedelta(seconds=120)
        self.fail=None;self.hang=Event();self.hang.set()
    def observation(self):
        now=datetime.now(timezone.utc)
        return LeaseObservation(now,self.expires,now+timedelta(seconds=180),now+timedelta(seconds=600))
    def check(self,lease):
        if lease!=self.lease: raise ExecutionError('STALE_LEASE')
    def input_for(self,lease):
        self.check(lease)
        return self.source,FrozenPolicy('fake-v1',self.profile.provider,self.profile.model,None,{}),self.observation(),'c'*64,'d'*64
    def observe(self,lease,renew=False):
        self.calls.append('observe');self.hang.wait()
        self.check(lease)
        if self.fail: raise ExecutionError(self.fail)
        return self.observation()
    def mark(self,*args): self.calls.append('mark')
    def start(self,lease,execution_id,profile,supervision):
        self.check(lease);self.calls.append('start');self.started=execution_id
        return execution_id,self.observation()
    def acknowledge(self,lease,candidate):
        self.check(lease);validate_candidate(candidate)
        assert candidate.binding.execution_id==self.started
        self.calls.append('ack');self.ack=(candidate.content_hash,candidate.binding_hash)
        return self.observation()
    def finish(self,lease,code,proof):
        self.check(lease);self.calls.append('finish');self.finished=code
    def recover(self,lease,proof): self.calls.append('recover')


@contextmanager
def setup(tmp_path,model='scripted-success-v1'):
    reference,_,_=stored(tmp_path)
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            source=SourceManifest(uuid4(),uuid4(),reference.audio_id,verified.descriptor)
        class Store:
            closed=False
            @contextmanager
            def acquire(self,manifest,*,cancellation):
                assert manifest.measurement()==source.measurement()
                try:
                    with boundary.acquire(reference,cancellation=cancellation) as audio:
                        yield audio
                finally: self.closed=True
        store=Store();profile=runtime_profile(model=model)
        lease=WorkerLease(source.consultation_id,uuid4(),uuid4(),WorkerIdentity(uuid4(),uuid4()),uuid4())
        uow=Uow(source,profile,lease);admission=Admission();cancel=Cancellation()
        def proof(lease,evidence):
            assert evidence.admission_id==admission.id
        runner=AttemptExecutionBoundary(uow,store,profile,host_boot_id=uuid4(),require_stop=proof)
        yield runner,uow,lease,admission,cancel,store


def test_success_is_memory_only_digest_ack_then_explicit_discard(tmp_path,caplog):
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        with runner.run_attempt(lease,admission,cancel) as handle:
            candidate=handle.candidate
            assert candidate.binding.attempt_id==lease.attempt_id
            assert uow.ack==(candidate.content_hash,candidate.binding_hash)
            assert not store.closed and not admission.released
            assert lease.token.hex not in repr(candidate)
        assert store.closed and admission.released and not admission.quarantined
        assert uow.finished=='CANDIDATE_DISCARDED'
        with pytest.raises(ExecutionError,match='CANDIDATE_CLOSED'): handle.candidate
        assert candidate.transcript.segments[0].text not in caplog.text
        assert uow.calls.index('start')<uow.calls.index('ack')<uow.calls.index('finish')


def test_idle_candidate_observes_cancellation_and_closes_owner(tmp_path):
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        with pytest.raises(ExecutionError,match='CANCELLED'):
            with runner.run_attempt(lease,admission,cancel) as handle:
                cancel.event.set()
                until=time.monotonic()+2
                while not store.closed and time.monotonic()<until: time.sleep(.01)
                assert store.closed and admission.released
                with pytest.raises(ExecutionError): handle.candidate
        assert uow.finished=='CANCELLED'


@pytest.mark.parametrize('model',['scripted-crash-v1','scripted-malformed-v1','scripted-memory-v1','scripted-flood-v1'])
def test_provider_failure_never_yields_or_acknowledges(tmp_path,model):
    with setup(tmp_path,model) as (runner,uow,lease,admission,cancel,store):
        with pytest.raises(ExecutionError):
            with runner.run_attempt(lease,admission,cancel): pytest.fail('candidate exposed')
        assert uow.ack is None and store.closed and admission.released


def test_stale_authority_during_idle_hold_rejects_candidate(tmp_path):
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        with pytest.raises(ExecutionError,match='STALE_LEASE'):
            with runner.run_attempt(lease,admission,cancel) as handle:
                uow.fail='STALE_LEASE'
                until=time.monotonic()+2
                while not store.closed and time.monotonic()<until: time.sleep(.01)
                assert store.closed
                with pytest.raises(ExecutionError): handle.candidate


def test_blocked_db_observation_stops_provider_without_new_control_threads(tmp_path):
    with setup(tmp_path,'scripted-hang-v1') as (runner,uow,lease,admission,cancel,store):
        # First authority observation blocks: no lifecycle write or GO can occur.
        uow.hang.clear()
        try:
            with pytest.raises(ExecutionError):
                with runner.run_attempt(lease,admission,cancel): pytest.fail('candidate exposed')
            assert uow.calls.count('observe')==1
            assert uow.ack is None and admission.quarantined and not admission.released
            with pytest.raises(ExecutionError,match='CAPACITY_EXCEEDED'):
                with runner.run_attempt(lease,admission,cancel): pass
        finally: uow.hang.set()


def test_unknown_start_ack_never_sends_go_and_does_not_retry(tmp_path,monkeypatch):
    from app.services.transcript.asr_adapter import SupervisedFakeAdapter
    invoked=[]
    def forbidden(*args,**kwargs): invoked.append(True);raise AssertionError('GO forbidden')
    monkeypatch.setattr(SupervisedFakeAdapter,'transcribe',forbidden)
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        original=uow.start
        def uncertain(*args):
            original(*args)
            raise ExecutionError('EXECUTION_OUTCOME_UNKNOWN')
        uow.start=uncertain
        with pytest.raises(ExecutionError,match='EXECUTION_OUTCOME_UNKNOWN'):
            with runner.run_attempt(lease,admission,cancel): pytest.fail('candidate exposed')
        assert not invoked and uow.calls.count('start')==1 and uow.ack is None
        assert uow.finished=='EXECUTION_OUTCOME_UNKNOWN' and store.closed


def test_unknown_digest_ack_drops_plaintext_without_provider_replay(tmp_path):
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        original=uow.acknowledge
        def uncertain(*args):
            original(*args)
            raise ExecutionError('EXECUTION_OUTCOME_UNKNOWN')
        uow.acknowledge=uncertain
        with pytest.raises(ExecutionError,match='EXECUTION_OUTCOME_UNKNOWN'):
            with runner.run_attempt(lease,admission,cancel): pytest.fail('candidate exposed')
        assert uow.calls.count('start')==1 and uow.calls.count('ack')==1
        assert store.closed and admission.released


def test_stop_proof_denial_keeps_quarantine_and_blocks_slot_reuse(tmp_path):
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        def deny(*args): raise ExecutionError('POLICY_REQUIRED')
        runner.require_stop=deny
        with pytest.raises(ExecutionError,match='CLEANUP_FAILED'):
            with runner.run_attempt(lease,admission,cancel) as handle:
                assert handle.candidate
        assert admission.quarantined and not admission.released and uow.finished is None
        proof=runner._quarantine[-1]
        with pytest.raises(ExecutionError,match='POLICY_REQUIRED'): runner.resolve_quarantine(proof)
        runner.require_stop=lambda *args:None
        runner.resolve_quarantine(proof)
        assert admission.released and uow.calls[-1]=='recover'


def test_cancel_before_verification_never_starts_provider(tmp_path):
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        cancel.event.set()
        with pytest.raises(ExecutionError,match='CANCELLED'):
            with runner.run_attempt(lease,admission,cancel): pytest.fail('candidate exposed')
        assert uow.started is None and uow.ack is None


def test_expired_idle_hold_drops_handle_without_consumer_access(tmp_path):
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        with pytest.raises(ExecutionError,match='DEADLINE_EXCEEDED'):
            with runner.run_attempt(lease,admission,cancel) as handle:
                # Tighten an already granted local budget; never extend it.
                handle._control.work_until=time.monotonic()+.04
                until=time.monotonic()+2
                while not store.closed and time.monotonic()<until: time.sleep(.01)
                assert store.closed
                with pytest.raises(ExecutionError): handle.candidate
        assert uow.finished=='DEADLINE_EXCEEDED'


def test_explicit_handle_close_stops_owner_and_releases_resources(tmp_path):
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        with runner.run_attempt(lease,admission,cancel) as handle:
            handle.close()
            assert store.closed and admission.released
            with pytest.raises(ExecutionError,match='CANDIDATE_CLOSED'): handle.candidate
        assert uow.finished=='CANDIDATE_DISCARDED'


@pytest.mark.parametrize('code',['SOURCE_MISSING','MALFORMED_AUDIO','UNSUPPORTED_AUDIO'])
def test_source_failure_is_not_misreported_as_provider_execution(tmp_path,code):
    from app.domain.audio_input import AudioInputError
    with setup(tmp_path) as (runner,uow,lease,admission,cancel,store):
        @contextmanager
        def missing(*args,**kwargs):
            raise AudioInputError(code)
            yield  # Context-manager protocol; entry fails before owning a snapshot.
        store.acquire=missing
        with pytest.raises(ExecutionError,match=code):
            with runner.run_attempt(lease,admission,cancel): pytest.fail('candidate exposed')
        assert uow.started is None and uow.ack is None and uow.finished==code
        assert admission.released and not admission.quarantined
