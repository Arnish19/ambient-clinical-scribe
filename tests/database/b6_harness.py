"""Guarded B6-only fixture composition. Importing this module opens no connection."""
from contextlib import contextmanager
import os
from time import monotonic
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.database.models.v2.processing import ProcessingAttempt, ProcessingRun, TranscriptionSource
from app.database.models.v2.processing_execution import ProcessingExecution
from app.database.models.v2.shared import (
    ArtifactRevision, AudioAccessGrant, AuditEvent, Consultation, ConsultationGrant,
    MutationReceipt, ReviewPrincipal,
)
from app.database.models.v2.transcript import TranscriptSegmentRow
from app.domain.execution_recovery import ExecutionKey, ExpectedAck, ExpectedStart
from app.domain.processing_intent import IntentRejected
from app.domain.transcription_execution import CandidateBinding, build_candidate
from app.services.processing.execution_recovery import ExecutionStatusReader, StatusGrant
from app.services.transcript.asr_adapter import runtime_profile
from migrations.preflight import EXECUTION
from migrations.safety import TEST_DATABASE, engine_for, target_url, verify_connection
from migrations.workflow import run_migration
from tests.database import b5_committed_harness as inventory
from tests.database.test_attempt_execution import execution_commands, prepare_execution

ROLLBACK_APPROVAL = 'ACS_MIGRATION_TEST_B6_ROLLBACK'
COMMITTED_APPROVAL = 'ACS_MIGRATION_TEST_B6_COMMITTED'
MODULES = {
    'rollback': (ROLLBACK_APPROVAL, 'tests/database/test_b6_status_rollback.py'),
    'committed': (COMMITTED_APPROVAL, 'tests/database/test_b6_recovery_committed.py'),
}


def approved(run_database, environment, mode):
    selected = MODULES[mode][0]
    other = {ROLLBACK_APPROVAL, COMMITTED_APPROVAL, inventory.APPROVAL, *inventory.OLDER_APPROVALS} - {selected}
    return (run_database and environment.get(selected) == TEST_DATABASE
            and not any(environment.get(name) for name in other))


@contextmanager
def database(request, mode):
    if not approved(request.config.getoption('--run-database'), os.environ, mode):
        pytest.skip(f'Separate B6 {mode} authorization required.')
    url = target_url(os.environ)
    profile = runtime_profile()
    engine = engine_for(url)
    try:
        with engine.connect() as owner:
            owner.detach()  # Closing the physical session releases the advisory lock.
            transaction = owner.begin()
            try:
                verify_connection(owner)
                assert owner.get_isolation_level() == 'READ COMMITTED'
                locked = owner.scalar(sa.text('SELECT pg_try_advisory_lock(21402,20)'))
                assert locked, 'Disposable database advisory lock is held.'
                empty = inventory.snapshot(owner)
                inventory.require_empty(empty, url.username)
                run_migration(owner, os.environ, 'upgrade', target=EXECUTION)
                owned = inventory.snapshot(owner)
                inventory.require_inventory(owned, url.username)
                fixture = prepare_execution(owner, profile=profile,
                                            lease_age_seconds=getattr(request, 'param', 0))
                if mode == 'rollback':
                    yield owner, fixture
                    assert inventory.snapshot(owner) == owned
                else:
                    transaction.commit()
                    try:
                        yield engine, fixture
                    finally:
                        with owner.begin():
                            verify_connection(owner)
                            # Same reviewed B5 object inventory. No B5 approvals or fixture are reused.
                            inventory.cleanup(owner, owned, url.username)
            finally:
                if transaction.is_active:
                    transaction.rollback()
            with owner.begin():
                assert inventory.snapshot(owner) == empty
    finally:
        engine.dispose()


@contextmanager
def verified_connection(engine):
    """Preflight outside the fresh transaction used by the status reader."""
    with engine.connect() as connection:
        connection.detach()
        with connection.begin():
            verify_connection(connection)
            assert not connection.scalar(sa.select(sa.func.pg_is_in_recovery()))
            assert connection.get_isolation_level() == 'READ COMMITTED'
        yield connection


@contextmanager
def fresh_transaction(engine):
    with verified_connection(engine) as connection, connection.begin():
        yield connection


@contextmanager
def commands(connection, fixture):
    request, _, _, _, profile, service = fixture
    with Session(bind=connection, join_transaction_mode='create_savepoint') as session, session.begin():
        yield execution_commands(session, request, service, profile)


def service_policy(fixture):
    request, _, _, _, _, service = fixture

    def authorize(actor, consultation_id, scope):
        if (actor, consultation_id, scope) == (service, request.consultation_id, 'transcription.status'):
            return StatusGrant(request.audio_id, 1, monotonic() + 20)
        return None

    return authorize


def reader(engine, fixture, *, transaction_factory=None):
    return ExecutionStatusReader(
        transaction_factory or (lambda: fresh_transaction(engine)),
        authorize_status=service_policy(fixture), require_transaction_policy=lambda: None,
    )


def expected_start(connection, fixture):
    request, rid, lease, source, profile, _ = fixture
    input_hash = connection.scalar(sa.select(ProcessingRun.input_hash).where(ProcessingRun.id == rid))
    key = ExecutionKey(request.consultation_id, rid, lease.attempt_id, uuid4())
    return ExpectedStart(key, source.id, input_hash, profile.policy_hash(input_hash),
                         *(uuid4() for _ in range(4)))


def start(command, fixture, expected):
    supervision = {name: getattr(expected, name) for name in (
        'supervisor_instance_id', 'host_boot_id', 'worker_session_id', 'admission_id',
    )}
    return command.start(fixture[2], expected.key.execution_id, fixture[4], supervision)


def candidate(connection, fixture, expected, *, text='B6_SYNTHETIC_PLAINTEXT_CANARY'):
    request, rid, lease, source, profile, _ = fixture
    request_hash = connection.scalar(sa.select(ProcessingRun.request_hash).where(ProcessingRun.id == rid))
    binding = CandidateBinding(request.consultation_id, rid, lease.attempt_id, expected.key.execution_id,
        source.id, request_hash, expected.input_hash, expected.execution_policy_hash)
    result = build_candidate(binding, source, profile, [{'start': '0', 'end': '0.001', 'text': text}], 'en')
    return result, ExpectedAck(expected.key, result.content_hash, result.binding_hash)


def lifecycle(connection):
    """Exact rows in lifecycle tables, including before/after receipt and audit checks."""
    tables = (ProcessingRun, ProcessingAttempt, ProcessingExecution, AuditEvent,
              MutationReceipt, ArtifactRevision, TranscriptSegmentRow, TranscriptionSource,
              Consultation, ConsultationGrant, AudioAccessGrant, ReviewPrincipal)
    return tuple(tuple(connection.execute(sa.select(model.__table__).order_by(model.id))) for model in tables)


def deny_cleanup(*args):
    raise IntentRejected('POLICY_REQUIRED')
