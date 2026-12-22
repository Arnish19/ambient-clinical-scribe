"""Prepared isolated PostgreSQL cases. Disabled by default; never auto-connect.

Rollback cases reuse the accepted exact-target/owner/catalog guards. Committed
cases have their own explicit opt-in and independent owned-object inventory.
"""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlalchemy.exc import DBAPIError
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from app.database.models.v2.processing import TranscriptionSource as Source, ProcessingRun as Run, ProcessingAttempt as Attempt, PROCESSING_TABLES
from app.database.models.v2.shared import (Consultation, ConsultationGrant, AudioAccessGrant,
    ReviewPrincipal, AuditEvent, MutationReceipt, SHARED_TABLES, V2Base)
from app.domain.audio_input import AudioDescriptor
from app.domain.processing_intent import (SourceManifest, FrozenPolicy, IntentRequest,
    WorkerIdentity, IntentRejected)
from app.domain.transcript_persistence import VerifiedAudioEvidence
from app.domain.revisions import IdempotencyConflict
from app.repositories.processing_repository import SQLProcessingRepository
from app.services.processing.intent_commands import IntentCommands, SQLIntentAuthorization
from migrations.preflight import PROCESSING, TRANSCRIPT
from migrations.safety import TEST_DATABASE, target_url, engine_for, verify_connection
from migrations.workflow import run_migration
from tests.database.test_migrations import migration_connection, catalog, populate
from tests.database.test_shared import seed
from tests.schema_comparison import default_schema_metadata
from tests.unit.test_audio_input_worker import pcm_wave

pytestmark = pytest.mark.database


def definitions(connection):
    """All public trigger/function bodies, extending the accepted catalog check."""
    return tuple(connection.execute(sa.text("""
      SELECT 'trigger', t.tgname, pg_get_triggerdef(t.oid)
      FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
      JOIN pg_namespace n ON n.oid=c.relnamespace
      WHERE n.nspname='public' AND NOT t.tgisinternal
      UNION ALL SELECT 'function',p.proname,pg_get_functiondef(p.oid)
      FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
      WHERE n.nspname='public' ORDER BY 1,2,3
    """)).tuples())


@pytest.fixture
def processing_connection(migration_connection):
    c = migration_connection
    before = catalog(c), definitions(c)
    nested = c.begin_nested()
    try:
        run_migration(c, os.environ, 'upgrade', target=PROCESSING)
        yield c
    finally:
        nested.rollback()
    assert (catalog(c), definitions(c)) == before


def prepare_run(connection, *, age_seconds=0):
    cid,human,machine = seed(connection)
    audio = connection.scalar(sa.select(Consultation.audio_id).where(Consultation.id==cid))
    for permission in ('read','edit'):
        connection.execute(ConsultationGrant.__table__.insert().values(id=uuid4(), consultation_id=cid,
            principal_id=human,permission=permission))
    connection.execute(AudioAccessGrant.__table__.insert().values(id=uuid4(),audio_id=audio,
        principal_id=human,permission='read'))
    data=pcm_wave()
    e=VerifiedAudioEvidence(audio,hashlib.sha256(data).hexdigest(),len(data),'snapshot-sha256-v1',10,'pcm-wave-frames-v1')
    manifest=SourceManifest(uuid4(),cid,audio,AudioDescriptor(uuid4(),e,'riff-pcm-v1',8000,1,2,80))
    connection.execute(Source.__table__.insert().values(id=manifest.id,consultation_id=cid,
        created_by=human,storage_namespace=manifest.storage_namespace,
        **{k:v for k,v in manifest.measurement().items() if k!='audio_id'}))
    request=IntentRequest(cid,audio,human,1,'synthetic-intent',FrozenPolicy('local-v1','faster-whisper','tiny',None))
    with Session(bind=connection,join_transaction_mode='create_savepoint') as session:
        repo=SQLProcessingRepository(session)
        if age_seconds:
            # Synthetic already-admitted history for bounded expiry tests; time
            # still derives from the server. No immutable row is rewritten.
            sampled=repo.now()-timedelta(seconds=age_seconds)
            repo.now=lambda:sampled
        c,_,_=repo.lock_run(cid)
        run=repo.insert_intent(request,manifest,repo.source_for_consultation(cid),c)
        identity=run.id
        session.commit()
    complete(connection)
    return request,identity,machine,manifest


def complete(connection):
    connection.execute(sa.text('SET CONSTRAINTS public.processing_consistent IMMEDIATE'))
    connection.execute(sa.text('SET CONSTRAINTS public.processing_consistent DEFERRED'))


def commands(session,request,machine):
    def service_scope(actor,cid,scope):
        if actor!=machine or cid!=request.consultation_id or scope not in {'transcription.execute','transcription.maintain'}:
            raise IntentRejected('FORBIDDEN')
    def policy(candidate):
        if candidate.document()!=request.policy.document():
            raise IntentRejected('POLICY_REQUIRED')
    # No synthetic stop proof is accepted as actual operational evidence.
    def stop(attempt,proof):
        raise IntentRejected('POLICY_REQUIRED')
    return IntentCommands(SQLProcessingRepository(session),SQLIntentAuthorization(session,
        require_service_scope=service_scope,require_policy=policy,require_stop_proof=stop))


def claim(connection,request,run_id,machine):
    with Session(bind=connection,join_transaction_mode='create_savepoint') as session:
        command=commands(session,request,machine)
        lease=command.claim(request.consultation_id,run_id,WorkerIdentity(machine,uuid4()))
        session.commit()
    complete(connection)
    return lease


def test_upgrade_equivalence_empty_downgrade_and_v1_preservation(migration_connection):
    c=migration_connection
    run_migration(c,os.environ,'upgrade',target=TRANSCRIPT)
    legacy=populate(c)
    before=catalog(c),definitions(c)
    run_migration(c,os.environ,'upgrade',target=PROCESSING)
    current=catalog(c),definitions(c)
    run_migration(c,os.environ,'upgrade',target=PROCESSING)
    assert (catalog(c),definitions(c))==current
    def include(obj,name,type_,reflected,compare_to):
        table=obj if type_=='table' else getattr(obj,'table',None)
        return table is not None and table.name in {*PROCESSING_TABLES,'audit_events'}
    context=MigrationContext.configure(c,opts=dict(include_schemas=True,compare_type=True,
        compare_server_default=True,include_object=include))
    from tests.revision_metadata import before_execution
    assert not compare_metadata(context,default_schema_metadata(before_execution(V2Base.metadata)))
    run_migration(c,os.environ,'downgrade',target=TRANSCRIPT)
    assert (catalog(c),definitions(c))==before
    from migrations.preflight import registered_metadata
    assert legacy=={name:c.execute(table.select()).all() for name,table in registered_metadata().tables.items()}


def test_idempotent_replay_conflict_and_rollback(processing_connection):
    c=processing_connection
    request,rid,machine,_=prepare_run(c)
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        command=commands(session,request,machine)
        assert command.admit(request,None).id==rid
        from dataclasses import replace
        with pytest.raises(IdempotencyConflict):
            command.admit(replace(request,expected_version=2),None)
        session.rollback()
    assert c.scalar(sa.select(sa.func.count()).select_from(Run))==1


@pytest.mark.parametrize('change',[{'input_hash':'b'*64},{'status':'succeeded'},{'attempt_count':3},
    {'input_version':2},{'idempotency_key':'changed'}])
def test_run_guard_rejects_invalid_history(processing_connection,change):
    c=processing_connection
    _,rid,_,_=prepare_run(c)
    with pytest.raises(DBAPIError) as error, c.begin_nested():
        c.execute(sa.update(Run).where(Run.id==rid).values(**change))
        complete(c)
    assert error.value.orig.pgcode=='23514'


@pytest.mark.parametrize('operation',['update','delete','truncate'])
def test_source_is_immutable(processing_connection,operation):
    c=processing_connection
    _,_,_,manifest=prepare_run(c)
    statement={'update':sa.update(Source).where(Source.id==manifest.id).values(sha256='f'*64),
        'delete':sa.delete(Source).where(Source.id==manifest.id),
        'truncate':sa.text('TRUNCATE public.transcription_sources')}[operation]
    with pytest.raises(DBAPIError) as error,c.begin_nested():
        c.execute(statement)
    # TRUNCATE may be refused by the referencing FK before the trigger.
    assert error.value.orig.pgcode in {'23514','0A000'}


def test_incomplete_attempt_set_fails_deferred_boundary(processing_connection):
    c=processing_connection
    request,rid,machine,_=prepare_run(c)
    lease=claim(c,request,rid,machine)
    with pytest.raises(DBAPIError) as error,c.begin_nested():
        c.execute(sa.update(Run).where(Run.id==rid).values(attempt_count=2))
        complete(c)
    assert error.value.orig.pgcode=='23514'
    assert c.scalar(sa.select(Run.active_attempt_id).where(Run.id==rid))==lease.attempt_id


def test_stale_token_and_cancel_block_renewal(processing_connection):
    from dataclasses import replace
    c=processing_connection
    request,rid,machine,_=prepare_run(c)
    lease=claim(c,request,rid,machine)
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        with pytest.raises(IntentRejected,match='STALE_LEASE'):
            commands(session,request,machine).heartbeat(replace(lease,token=uuid4()))
        session.rollback()
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        commands(session,request,machine).request_cancel(request.consultation_id,rid,request.requested_by)
        session.commit()
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        command=commands(session,request,machine)
        with pytest.raises(IntentRejected,match='STALE_LEASE'):
            command.heartbeat(lease)
        command.acknowledge_cancel(lease,cleanup_confirmed=True)
        session.commit()
    complete(c)
    assert c.scalar(sa.select(Run.status).where(Run.id==rid))=='cancelled'


def test_atomic_claim_rollback_restores_pointer_counter_and_audit(processing_connection):
    c=processing_connection
    request,rid,machine,_=prepare_run(c)
    before=c.scalar(sa.select(sa.func.count()).select_from(AuditEvent))
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        commands(session,request,machine).claim(request.consultation_id,rid,WorkerIdentity(machine,uuid4()))
        session.rollback()
    assert c.scalar(sa.select(Run.attempt_count).where(Run.id==rid))==0
    assert c.scalar(sa.select(sa.func.count()).select_from(Attempt))==0
    assert c.scalar(sa.select(sa.func.count()).select_from(AuditEvent))==before


def test_cross_consultation_source_reference_is_rejected(processing_connection):
    c=processing_connection
    req,rid,_,_=prepare_run(c)
    cid,human,_=seed(c)
    values=dict(c.execute(sa.select(Run.__table__).where(Run.id==rid)).mappings().one())
    values.update(id=uuid4(),consultation_id=cid,requested_by=human,idempotency_key='other')
    with pytest.raises(DBAPIError) as error,c.begin_nested():
        c.execute(Run.__table__.insert().values(**values))
    assert error.value.orig.pgcode=='23503'


def test_revocation_reconciliation_and_quarantine(processing_connection):
    c=processing_connection
    request,rid,machine,_=prepare_run(c)
    lease=claim(c,request,rid,machine)
    c.execute(sa.update(ReviewPrincipal).where(ReviewPrincipal.id==request.requested_by).values(active=False))
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        command=commands(session,request,machine)
        with pytest.raises(IntentRejected,match='FORBIDDEN'):
            command.heartbeat(lease)
        command.reconcile(request.consultation_id,rid,machine)
        assert command.repo.quarantined(request.consultation_id)
        session.commit()
    complete(c)
    assert c.scalar(sa.select(Run.terminal_code).where(Run.id==rid))=='AUTHORITY_REVOKED'
    assert c.scalar(sa.select(sa.func.count()).select_from(MutationReceipt))==1


def test_populated_downgrade_refuses_without_catalog_change(processing_connection):
    c=processing_connection
    prepare_run(c)
    before=catalog(c),definitions(c)
    with pytest.raises(Exception),c.begin_nested():
        run_migration(c,os.environ,'downgrade',target=TRANSCRIPT)
    assert (catalog(c),definitions(c))==before


@pytest.fixture
def committed_processing_database(request):
    """Independent exact opt-in/inventory; never extend older cleanup fixtures."""
    if (not request.config.getoption('--run-database') or
            os.environ.get('ACS_MIGRATION_TEST_COMMITTED_PROCESSING_SCENARIOS')!=TEST_DATABASE):
        pytest.skip('Separate committed processing lifecycle authorization required')
    url=target_url(os.environ)
    engine=engine_for(url)
    try:
        with engine.connect() as owner:
            verify_connection(owner)
            owner.execute(sa.text('SELECT pg_advisory_lock(21402,20)'))
            before=catalog(owner),definitions(owner)
            if before!=((("schema","public","",url.username),),()):
                pytest.fail('Committed processing tests require an empty catalog; no cleanup attempted.',pytrace=False)
            owner.commit()
            try:
                run_migration(owner,os.environ,'upgrade',target=PROCESSING)
                fixture=prepare_run(owner,age_seconds=120)
                owned=catalog(owner),definitions(owner)
                owner.commit()
            except BaseException:
                owner.rollback()
                assert (catalog(owner),definitions(owner))==before
                raise
            try:
                yield engine,fixture
            finally:
                verify_connection(owner)
                if (catalog(owner),definitions(owner))!=owned:
                    pytest.fail('Unexpected catalog drift; processing cleanup refused.',pytrace=False)
                # Exactly the reviewed synthetic objects created by this fixture.
                owner.execute(sa.text('DROP TRIGGER processing_revision_source ON public.artifact_revisions'))
                owner.execute(sa.text('DROP TRIGGER processing_cleanup ON public.audit_events'))
                owner.execute(sa.text('DROP INDEX public.uq_processing_cleanup'))
                owner.execute(sa.text('ALTER TABLE public.processing_runs DROP CONSTRAINT fk_run_active'))
                for name in reversed(PROCESSING_TABLES):
                    owner.execute(sa.text('DROP TABLE public.'+name))
                for name in ('cleanup','consistent','attempt_guard','run_guard','revision_source','source'):
                    owner.execute(sa.text('DROP FUNCTION public.acs_processing_'+name+'()'))
                for name in ('transcript_complete','transcript_profile'):
                    owner.execute(sa.text('DROP TRIGGER '+name+' ON public.artifact_revisions'))
                owner.execute(sa.text('DROP TABLE public.transcript_segments'))
                for name in ('complete','child','profile'):
                    owner.execute(sa.text('DROP FUNCTION public.acs_transcript_'+name+'()'))
                for kind in ('transcript','soap','icd'):
                    owner.execute(sa.text(f'ALTER TABLE public.consultations DROP CONSTRAINT fk_head_{kind}'))
                for name in (*reversed(SHARED_TABLES),'soap_notes','transcripts','audio_files','alembic_version'):
                    owner.execute(sa.text('DROP TABLE public.'+name))
                for name in ('acs_consultation_update','acs_revision_insert','acs_principal_identity','acs_shared_immutable'):
                    owner.execute(sa.text('DROP FUNCTION public.'+name+'()'))
                owner.execute(sa.text('DROP TYPE public.audiostatus'))
                owner.commit()
                assert (catalog(owner),definitions(owner))==before
                owner.execute(sa.text('SELECT pg_advisory_unlock(21402,20)'))
                owner.rollback()
    finally:
        engine.dispose()


def test_concurrent_claims_have_one_committed_owner(committed_processing_database):
    engine,(req,rid,machine,_)=committed_processing_database
    barrier=Barrier(2)
    def worker():
        with engine.connect() as connection:
            verify_connection(connection)
            barrier.wait(timeout=10)
            try:
                lease=claim(connection,req,rid,machine)
                connection.commit()
                return lease
            except IntentRejected as error:
                connection.rollback()
                assert error.code=='NOT_ELIGIBLE'
                return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:worker(),range(2)))
    assert sum(result is not None for result in results)==1
    with engine.connect() as c:
        verify_connection(c)
        assert c.scalar(sa.select(sa.func.count()).select_from(Attempt))==1
        assert c.scalar(sa.select(Run.attempt_count).where(Run.id==rid))==1


def test_actual_commit_checks_attempt_closure(committed_processing_database):
    engine,(req,rid,machine,_)=committed_processing_database
    with engine.begin() as c:
        verify_connection(c)
        lease=claim(c,req,rid,machine)
    with pytest.raises(DBAPIError):
        with engine.begin() as c:
            verify_connection(c)
            # Locally valid row shape but inconsistent history at actual COMMIT.
            c.execute(sa.update(Run).where(Run.id==rid).values(attempt_count=2))
    with engine.connect() as c:
        verify_connection(c)
        assert c.scalar(sa.select(Run.attempt_count).where(Run.id==rid))==1
        assert c.scalar(sa.select(Run.active_attempt_id).where(Run.id==rid))==lease.attempt_id


def test_restart_keeps_claim_and_cancellation_receipt(committed_processing_database):
    engine,(req,rid,machine,_)=committed_processing_database
    with engine.begin() as c:
        verify_connection(c)
        lease=claim(c,req,rid,machine)
    # Fresh connection/session/command instance cannot resume with a new owner.
    with engine.begin() as c:
        verify_connection(c)
        with Session(bind=c,join_transaction_mode='create_savepoint') as session:
            command=commands(session,req,machine)
            with pytest.raises(IntentRejected,match='NOT_ELIGIBLE'):
                command.claim(req.consultation_id,rid,WorkerIdentity(machine,uuid4()))
            command.request_cancel(req.consultation_id,rid,req.requested_by)
            session.commit()
    with engine.begin() as c:
        verify_connection(c)
        with Session(bind=c,join_transaction_mode='create_savepoint') as session:
            command=commands(session,req,machine)
            command.acknowledge_cancel(lease,cleanup_confirmed=True)
            session.commit()
    with engine.connect() as c:
        verify_connection(c)
        with Session(bind=c,join_transaction_mode='create_savepoint') as session:
            run=commands(session,req,machine).admit(req,None)
            assert run.status=='cancelled' and run.terminal_receipt_id is not None
            assert not SQLProcessingRepository(session).quarantined(req.consultation_id)


@pytest.mark.parametrize('same_key',[True,False])
def test_concurrent_admission_uniqueness(committed_processing_database,same_key):
    from dataclasses import replace
    engine,(req,rid,machine,manifest)=committed_processing_database
    with engine.begin() as c:
        verify_connection(c)
        with Session(bind=c,join_transaction_mode='create_savepoint') as session:
            commands(session,req,machine).request_cancel(req.consultation_id,rid,req.requested_by)
            session.commit()
    barrier=Barrier(2)
    def admit(number):
        candidate=replace(req,key='next' if same_key else 'next-'+str(number))
        with engine.begin() as c:
            verify_connection(c)
            barrier.wait(timeout=10)
            with Session(bind=c,join_transaction_mode='create_savepoint') as session:
                command=commands(session,req,machine)
                existing=command.preflight(candidate)
                if existing is not None:
                    return existing.id
                # DB-only acceptance of an already verified registered manifest;
                # retained-source capability tests cover its separate IO gate.
                consultation,_,_=command.repo.lock_run(req.consultation_id)
                try:
                    result=command.repo.insert_intent(candidate,manifest,
                        command.repo.source_for_consultation(req.consultation_id),consultation)
                    identity=result.id
                    session.commit()
                    return identity
                except IntentRejected as error:
                    session.rollback()
                    assert error.code=='NOT_ELIGIBLE'
                    return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(admit,range(2)))
    if same_key:
        assert results[0] is not None and results[0]==results[1]
    else:
        assert sum(x is not None for x in results)==1
    with engine.connect() as c:
        verify_connection(c)
        assert c.scalar(sa.select(sa.func.count()).select_from(Run).where(Run.status=='running'))==1


def short_lease(connection,req,rid,machine):
    """Synthetic owner near expiry, preserving every immutable time constraint."""
    from app.domain.processing_intent import WorkerLease
    c=connection
    c.execute(sa.select(Consultation.id).where(Consultation.id==req.consultation_id).with_for_update())
    row=c.execute(sa.select(Run.__table__).where(Run.id==rid).with_for_update()).mappings().one()
    now=c.scalar(sa.select(sa.func.clock_timestamp()))
    claimed=now-timedelta(seconds=118)
    hard=min(claimed+timedelta(seconds=180),row['intent_deadline_at'])
    worker=WorkerIdentity(machine,uuid4())
    lease=WorkerLease(req.consultation_id,rid,uuid4(),worker,uuid4())
    c.execute(Attempt.__table__.insert().values(id=lease.attempt_id,run_id=rid,consultation_id=req.consultation_id,
        number=1,worker_principal_id=machine,worker_instance_id=worker.instance_id,lease_token=lease.token,
        claimed_at=claimed,hard_deadline_at=hard,last_heartbeat_at=claimed,state='leased',
        lease_expires_at=claimed+timedelta(seconds=120)))
    c.execute(sa.update(Run).where(Run.id==rid).values(active_attempt_id=lease.attempt_id,
        attempt_count=1,phase='input_verification'))
    complete(c)
    return lease


def test_expiry_after_lock_wait_uses_fresh_database_time(committed_processing_database):
    from threading import Event
    engine,(req,rid,machine,_)=committed_processing_database
    with engine.begin() as c:
        verify_connection(c)
        lease=short_lease(c,req,rid,machine)
    waiting=Event()
    def renew():
        with engine.begin() as c:
            verify_connection(c)
            waiting.set()
            with Session(bind=c,join_transaction_mode='create_savepoint') as session:
                with pytest.raises(IntentRejected,match='STALE_LEASE'):
                    commands(session,req,machine).heartbeat(lease)
                session.rollback()
    with engine.begin() as blocker:
        verify_connection(blocker)
        blocker.execute(sa.select(Consultation.id).where(Consultation.id==req.consultation_id).with_for_update())
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(renew)
            assert waiting.wait(timeout=5)
            blocker.execute(sa.text('SELECT pg_sleep(2.2)'))
            blocker.commit()
            future.result(timeout=10)
    with engine.begin() as c:
        verify_connection(c)
        with Session(bind=c,join_transaction_mode='create_savepoint') as session:
            command=commands(session,req,machine)
            run=command.reconcile(req.consultation_id,rid,machine)
            assert run.status=='failed' and run.terminal_code=='WORKER_LOST'
            assert command.repo.quarantined(req.consultation_id)
            with pytest.raises(IntentRejected):
                command.acknowledge_cancel(lease,cleanup_confirmed=True)
            session.commit()


def test_cancel_races_heartbeat_without_resurrecting_lease(committed_processing_database):
    engine,(req,rid,machine,_)=committed_processing_database
    with engine.begin() as c:
        verify_connection(c)
        lease=claim(c,req,rid,machine)
    barrier=Barrier(2)
    def action(cancel):
        with engine.begin() as c:
            verify_connection(c)
            barrier.wait(timeout=10)
            with Session(bind=c,join_transaction_mode='create_savepoint') as session:
                command=commands(session,req,machine)
                if cancel:
                    command.request_cancel(req.consultation_id,rid,req.requested_by)
                else:
                    try:
                        command.heartbeat(lease)
                    except IntentRejected as error:
                        assert error.code=='STALE_LEASE'
                session.commit()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(action,[True,False]))
    with engine.connect() as c:
        verify_connection(c)
        assert c.scalar(sa.select(Run.phase).where(Run.id==rid))=='cancelling'
        assert c.scalar(sa.select(sa.func.count()).select_from(Attempt))==1


def test_committed_safe_retry_budget_requires_real_backoff(committed_processing_database):
    import time
    engine,(req,rid,machine,_)=committed_processing_database
    for number in (1,2,3):
        with engine.begin() as c:
            verify_connection(c)
            lease=claim(c,req,rid,machine)
        with engine.begin() as c:
            verify_connection(c)
            with Session(bind=c,join_transaction_mode='create_savepoint') as session:
                run=commands(session,req,machine).release_retry(lease,cleanup_confirmed=True)
                assert run.attempt_count==number
                assert run.status==('failed' if number==3 else 'running')
                session.commit()
        if number<3:
            with engine.begin() as c:
                verify_connection(c)
                with Session(bind=c,join_transaction_mode='create_savepoint') as session:
                    with pytest.raises(IntentRejected,match='NOT_ELIGIBLE'):
                        commands(session,req,machine).claim(req.consultation_id,rid,WorkerIdentity(machine,uuid4()))
            # No DB transaction or consultation lock is held during backoff.
            time.sleep(5.1 if number==1 else 30.1)
    with engine.connect() as c:
        verify_connection(c)
        assert c.scalar(sa.select(Run.terminal_code).where(Run.id==rid))=='RETRY_EXHAUSTED'
        assert c.scalar(sa.select(sa.func.count()).select_from(Attempt))==3
        assert c.scalar(sa.select(sa.func.count()).select_from(MutationReceipt))==1


def test_retained_bytes_and_admission_roll_back_together_without_deletion(processing_connection,tmp_path):
    from app.domain.audio_input import TrustedAudioRef
    from app.services.audio.verified_input import LinuxAudioInputBoundary
    from app.services.audio.retained_source import RetainedSourceStore
    from tests.unit.test_verified_audio_input import Token
    c=processing_connection
    cid,human,machine=seed(c)
    audio=c.scalar(sa.select(Consultation.audio_id).where(Consultation.id==cid))
    for permission in ('read','edit'):
        c.execute(ConsultationGrant.__table__.insert().values(id=uuid4(),consultation_id=cid,
            principal_id=human,permission=permission))
    c.execute(AudioAccessGrant.__table__.insert().values(id=uuid4(),audio_id=audio,principal_id=human,permission='read'))
    req=IntentRequest(cid,audio,human,1,'retention',FrozenPolicy('local-v1','faster-whisper','tiny',None))
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    ref=TrustedAudioRef(audio,str(uuid4())+'.wav')
    data=pcm_wave()
    (upload/ref.stored_basename).write_bytes(data)
    with RetainedSourceStore(retained,require_storage_policy=lambda m:None) as store,LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(ref,cancellation=Token()) as verified:
            with store.prepare(verified,uuid4(),cid,cancellation=Token()) as prepared:
                # This savepoint's outcome is known before releasing the flock
                # and before pytest may remove its synthetic retained directory.
                transaction=c.begin_nested()
                try:
                    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
                        run=commands(session,req,machine).admit(req,prepared)
                        identity=run.id
                        session.commit()
                    complete(c)
                    assert c.scalar(sa.select(Run.source_id).where(Run.id==identity))==prepared.manifest.id
                    assert c.scalar(sa.select(Source.sha256).where(Source.id==prepared.manifest.id))==hashlib.sha256(data).hexdigest()
                finally:
                    transaction.rollback()
                assert c.scalar(sa.select(Run.id).where(Run.id==identity)) is None
                assert c.scalar(sa.select(Source.id).where(Source.id==prepared.manifest.id)) is None
                assert (retained/(str(prepared.manifest.id)+'.wav')).read_bytes()==data


def test_cleanup_confirmation_unique_and_terminal_history_immutable(processing_connection):
    c=processing_connection
    req,rid,machine,_=prepare_run(c)
    lease=claim(c,req,rid,machine)
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        command=commands(session,req,machine)
        command.request_cancel(req.consultation_id,rid,req.requested_by)
        command.acknowledge_cancel(lease,cleanup_confirmed=True)
        session.commit()
    complete(c)
    with pytest.raises(DBAPIError) as error,c.begin_nested():
        c.execute(AuditEvent.__table__.insert().values(id=uuid4(),consultation_id=req.consultation_id,
            actor_id=machine,action='processing.attempt.cleanup_confirmed',target_type='processing_attempt',
            target_id=lease.attempt_id,request_id=uuid4(),consultation_version=1,safe_metadata={'proof':'owner_cleanup'}))
    assert error.value.orig.pgcode=='23505'
    assert error.value.orig.diag.constraint_name=='uq_processing_cleanup'
    with pytest.raises(DBAPIError) as error,c.begin_nested():
        c.execute(sa.update(Run).where(Run.id==rid).values(terminal_code='WORKER_LOST'))
    assert error.value.orig.pgcode=='23514'


@pytest.mark.parametrize('variant',['missing_binding','changed_hash','changed_duration'])
def test_future_revision_must_match_registered_source(processing_connection,variant):
    from app.database.models.v2.shared import ArtifactRevision
    from tests.database.test_shared import revision_values
    c=processing_connection
    req,_,machine,manifest=prepare_run(c)
    binding=manifest.descriptor.evidence.binding()
    # Positive control: an unprofiled envelope with exact source identity stays
    # compatible with shared storage. No clinical head is advanced here.
    c.execute(ArtifactRevision.__table__.insert().values(**revision_values(req.consultation_id,machine,
        provenance={'audio_identity':binding})))
    values=revision_values(req.consultation_id,machine,sequence=2,provenance={'audio_identity':binding})
    if variant=='missing_binding':
        values['provenance']={}
    elif variant=='changed_hash':
        values['provenance']={'audio_identity':binding|{'sha256':'f'*64}}
    else:
        values['payload']={'transcript_storage':'segments-v1','audio_duration_ms':11}
    with pytest.raises(DBAPIError) as error,c.begin_nested():
        c.execute(ArtifactRevision.__table__.insert().values(**values))
    assert error.value.orig.pgcode=='23514'
    assert error.value.orig.diag.message_primary=='Revision contradicts retained source'
