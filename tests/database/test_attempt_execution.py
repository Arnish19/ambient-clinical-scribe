"""Prepared rollback-only B5 PostgreSQL cases. Disabled without --run-database.

No provider, audio, or physical-stop certification is performed here. Synthetic
metadata exercises real durable fences/deferred checks inside the accepted
outer rollback/catalog restoration harness. No committed/concurrent cases.
"""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4
import hashlib
import os

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlalchemy.exc import DBAPIError
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from app.database.models.v2.shared import Consultation,ConsultationGrant,AudioAccessGrant,V2Base
from app.database.models.v2.processing import TranscriptionSource as Source,ProcessingRun as Run,ProcessingAttempt as Attempt
from app.database.models.v2.processing_execution import ProcessingExecution as Execution
from app.domain.audio_input import AudioDescriptor
from app.domain.processing_intent import SourceManifest,FrozenPolicy,IntentRequest,WorkerIdentity,IntentRejected
from app.domain.transcript_persistence import VerifiedAudioEvidence
from app.domain.transcription_execution import CandidateBinding,ExecutionError,build_candidate
from app.repositories.processing_execution_repository import SQLExecutionRepository,ExecutionCommands
from app.services.transcript.asr_adapter import runtime_profile
from migrations.diagnostics import PopulatedExecutionDowngradeRefused
from migrations.preflight import EXECUTION,PROCESSING
from migrations.workflow import run_migration
from tests.database.test_migrations import migration_connection,catalog,populate
from tests.database.test_shared import seed
from tests.database.test_processing_intent import definitions,commands as base_commands
from tests.schema_comparison import default_schema_metadata
from tests.unit.test_audio_input_worker import pcm_wave

pytestmark=pytest.mark.database


@pytest.fixture
def execution_connection(migration_connection):
    before=catalog(migration_connection),definitions(migration_connection)
    nested=migration_connection.begin_nested()
    try:
        run_migration(migration_connection,os.environ,'upgrade',target=EXECUTION)
        yield migration_connection
    finally: nested.rollback()
    assert (catalog(migration_connection),definitions(migration_connection))==before


def complete(connection):
    connection.execute(sa.text('SET CONSTRAINTS public.processing_consistent IMMEDIATE'))
    connection.execute(sa.text('SET CONSTRAINTS public.processing_consistent DEFERRED'))


@pytest.fixture
def running(execution_connection):
    connection=execution_connection
    fixture=prepare_execution(connection)
    complete(connection)
    yield connection,*fixture


def prepare_execution(connection, *, lease_age_seconds=0, profile=None):
    """Seed synthetic execution input inside the caller's transaction."""
    cid,human,machine=seed(connection)
    audio=connection.scalar(sa.select(Consultation.audio_id).where(Consultation.id==cid))
    for permission in ('read','edit'):
        connection.execute(ConsultationGrant.__table__.insert().values(id=uuid4(),consultation_id=cid,
            principal_id=human,permission=permission))
    connection.execute(AudioAccessGrant.__table__.insert().values(id=uuid4(),audio_id=audio,principal_id=human,permission='read'))
    data=pcm_wave()
    if profile is None:
        profile=runtime_profile()
    evidence=VerifiedAudioEvidence(audio,hashlib.sha256(data).hexdigest(),len(data),'snapshot-sha256-v1',10,'pcm-wave-frames-v1')
    manifest=SourceManifest(uuid4(),cid,audio,AudioDescriptor(uuid4(),evidence,'riff-pcm-v1',8000,1,2,80))
    connection.execute(Source.__table__.insert().values(id=manifest.id,consultation_id=cid,created_by=human,
        storage_namespace=manifest.storage_namespace,**{k:v for k,v in manifest.measurement().items() if k!='audio_id'}))
    request=IntentRequest(cid,audio,human,1,'synthetic-execution',FrozenPolicy('fake-v1','fake-asr',profile.model,None))
    with Session(bind=connection,join_transaction_mode='create_savepoint') as session:
        repo=SQLExecutionRepository(session)
        auth=base_commands(session,request,machine).auth
        def runtime(candidate,options):
            if candidate!=profile or not candidate.matches(request.policy): raise IntentRejected('POLICY_REQUIRED')
        def cleanup(*args): raise IntentRejected('POLICY_REQUIRED')
        command=ExecutionCommands(repo,auth,require_runtime=runtime,require_cleanup=cleanup)
        now=repo.now
        c,_,_=repo.lock_run(cid)
        if lease_age_seconds:
            sampled=now()-timedelta(seconds=lease_age_seconds)
            repo.now=lambda:sampled
        try:
            run=repo.insert_intent(request,manifest,repo.source_for_consultation(cid),c)
            run_id=run.id
            lease=command.claim(cid,run_id,WorkerIdentity(machine,uuid4()))
        finally:
            if lease_age_seconds:
                repo.now=now
        command.mark_input_verified(lease,manifest,SimpleNamespace(descriptor=manifest.descriptor))
        session.commit()
    return request,run_id,lease,manifest,profile,machine


def execution_commands(session,request,machine,profile):
    def runtime(candidate,options):
        if candidate!=profile or not candidate.matches(request.policy): raise IntentRejected('POLICY_REQUIRED')
    def cleanup(*args): raise IntentRejected('POLICY_REQUIRED')
    return ExecutionCommands(SQLExecutionRepository(session),base_commands(session,request,machine).auth,
        require_runtime=runtime,require_cleanup=cleanup)


def start(session,request,machine,profile,lease,identity=None):
    command=execution_commands(session,request,machine,profile)
    identity=identity or uuid4()
    supervision={k:uuid4() for k in ('supervisor_instance_id','host_boot_id','worker_session_id','admission_id')}
    command.start(lease,identity,profile,supervision)
    return command,identity,supervision


def test_upgrade_empty_downgrade_v1_preservation_and_exact_metadata(migration_connection):
    c=migration_connection
    run_migration(c,os.environ,'upgrade',target=PROCESSING)
    legacy=populate(c);before=catalog(c),definitions(c)
    run_migration(c,os.environ,'upgrade',target=EXECUTION)
    def include(obj,name,type_,reflected,compare_to):
        table=obj if type_=='table' else getattr(obj,'table',None)
        return table is not None and table.name in {'processing_runs','processing_attempt_executions'}
    context=MigrationContext.configure(c,opts=dict(include_schemas=True,compare_type=True,
        compare_server_default=True,include_object=include))
    assert not compare_metadata(context,default_schema_metadata(V2Base.metadata))
    run_migration(c,os.environ,'downgrade',target=PROCESSING)
    assert (catalog(c),definitions(c))==before
    from migrations.preflight import registered_metadata
    assert legacy=={name:c.execute(t.select()).all() for name,t in registered_metadata().tables.items()}


def test_start_digest_ack_idempotency_and_no_clinical_publication(running):
    c,request,rid,lease,source,profile,machine=running
    counts={name:c.scalar(sa.text(f'SELECT count(*) FROM public.{name}')) for name in ('artifact_revisions','transcript_segments','audit_events','mutation_receipts')}
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        command,eid,supervision=start(session,request,machine,profile,lease)
        command.start(lease,eid,profile,supervision)
        run=session.get(Run,rid)
        binding=CandidateBinding(request.consultation_id,rid,lease.attempt_id,eid,source.id,
            run.request_hash,run.input_hash,profile.policy_hash(run.input_hash))
        candidate=build_candidate(binding,source,profile,[dict(start='0',end='0.001',text='synthetic-private')],'en')
        command.acknowledge(lease,candidate);command.acknowledge(lease,candidate)
        assert run.status=='running' and run.phase=='result_recorded'
        assert session.get(Attempt,lease.attempt_id).state=='leased'
        assert session.scalar(sa.select(sa.func.count()).select_from(Execution))==1
        session.commit()
    complete(c)
    assert counts=={name:c.scalar(sa.text(f'SELECT count(*) FROM public.{name}')) for name in counts}
    row=c.execute(sa.select(Execution.__table__)).one()
    assert 'synthetic-private' not in str(row)


@pytest.mark.parametrize('field,value,accepted', [
    pytest.param('configuration', {
        'beam_size': 1, 'temperature': 0.5, 'language_hint': 'en',
        'vad_filter': False, 'compute_type': None,
    }, True, id='allowed-configuration-keys'),
    pytest.param('unknown', True, False, id='unknown-profile-key'),
    pytest.param('configuration', {'unknown': True}, False, id='unknown-configuration-key'),
    pytest.param('configuration', [], False, id='configuration-array'),
    pytest.param('configuration', {'beam_size': True}, False, id='configuration-value-type'),
    pytest.param('configuration', {'temperature': 2}, False, id='configuration-value-range'),
    pytest.param('limits', [], False, id='limits-array'),
    pytest.param('limits', {}, False, id='missing-limit-keys'),
    pytest.param('limits.unknown', 1, False, id='unknown-limit-key'),
    pytest.param('limits.max_fds', 15, False, id='limit-value-range'),
    pytest.param('limits.cpu_seconds', 1.5, False, id='limit-value-format'),
])
def test_execution_insert_validates_nested_runtime_profile(running, monkeypatch, field, value, accepted):
    connection, request, run_id, lease, _, profile, machine = running
    document = profile.document()
    key, _, nested = field.partition('.')
    if nested:
        document[key][nested] = value
    else:
        document[key] = value
    # Bypass profile construction checks so each payload reaches the INSERT trigger.
    monkeypatch.setattr(type(profile), 'document', lambda _: document)

    with Session(bind=connection, join_transaction_mode='create_savepoint') as session:
        if accepted:
            _, execution_id, _ = start(session, request, machine, profile, lease)
            assert session.get(Execution, execution_id).runtime_profile == document
        else:
            with pytest.raises(DBAPIError) as error:
                start(session, request, machine, profile, lease)
            assert error.value.orig.pgcode == '23514'
        session.rollback()
    assert connection.scalar(sa.select(sa.func.count()).select_from(Execution)) == 0
    assert connection.scalar(sa.select(Run.phase).where(Run.id == run_id)) == 'input_verified'


@pytest.mark.parametrize('field',['token','attempt_id','run_id','consultation_id'])
def test_invalid_owner_fence_cannot_start(running,field):
    c,request,rid,lease,source,profile,machine=running
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        with pytest.raises((ExecutionError,IntentRejected)):
            start(session,request,machine,profile,replace(lease,**{field:uuid4()}))
        session.rollback()
    assert c.scalar(sa.select(sa.func.count()).select_from(Execution))==0


@pytest.mark.parametrize('change',[{'input_hash':'b'*64},{'source_id':uuid4()},
    {'candidate_content_hash':'a'*64},{'runtime_profile':{'text':'forbidden'}}])
def test_execution_identity_and_result_shape_are_database_guarded(running,change):
    c,request,rid,lease,source,profile,machine=running
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        _,eid,_=start(session,request,machine,profile,lease);session.commit()
    complete(c)
    nested=c.begin_nested()
    try:
        with pytest.raises(DBAPIError):
            c.execute(Execution.__table__.update().where(Execution.id==eid).values(**change))
            complete(c)
    finally: nested.rollback()


def test_deferred_start_requires_matching_phase_and_rollback_is_atomic(running):
    c,request,rid,lease,source,profile,machine=running
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        _,eid,_=start(session,request,machine,profile,lease)
        session.rollback()
    assert c.scalar(sa.select(sa.func.count()).select_from(Execution))==0
    assert c.scalar(sa.select(Run.phase).where(Run.id==rid))=='input_verified'
    nested=c.begin_nested()
    try:
        with pytest.raises(DBAPIError):
            c.execute(Run.__table__.update().where(Run.id==rid).values(phase='executing'))
            complete(c)
    finally: nested.rollback()


def test_populated_downgrade_refuses_and_restores_all_catalog_definitions(running):
    c,request,rid,lease,source,profile,machine=running
    with Session(bind=c,join_transaction_mode='create_savepoint') as session:
        start(session,request,machine,profile,lease);session.commit()
    complete(c);before=catalog(c),definitions(c)
    nested=c.begin_nested()
    try:
        with pytest.raises(PopulatedExecutionDowngradeRefused):
            run_migration(c,os.environ,'downgrade',target=PROCESSING)
    finally: nested.rollback()
    assert (catalog(c),definitions(c))==before
