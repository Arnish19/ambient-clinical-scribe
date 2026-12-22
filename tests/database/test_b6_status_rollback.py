"""B6 SQL projection cases in a single rollback-protected owner transaction."""
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from app.database.models.v2.shared import AudioAccessGrant, ConsultationGrant, ReviewPrincipal
from app.domain.execution_recovery import ObservationKind, observe_record
from app.repositories.execution_status_repository import status_statement
from tests.database import b6_harness as harness
from tests.database.test_attempt_execution import prepare_execution

pytestmark = pytest.mark.database


@pytest.fixture
def rollback_database(request):
    with harness.database(request, 'rollback') as database:
        yield database


def project(connection, actor, audio_id, expected):
    row = connection.execute(status_statement(actor, audio_id, expected.key)).one()
    if row.authorized_attempt_id is None:
        assert row.id is None and row.candidate_binding_hash is None
        return ObservationKind.UNAVAILABLE, None
    observed = observe_record(row if row.id is not None else None, expected)
    return observed.kind, observed.recorded_at


def acknowledged(connection, fixture):
    expected = harness.expected_start(connection, fixture)
    candidate, ack = harness.candidate(connection, fixture, expected)
    with harness.commands(connection, fixture) as command:
        harness.start(command, fixture, expected)
        command.acknowledge(fixture[2], candidate)
    return expected, ack


def test_authorized_projection_distinguishes_absent_start_and_recorded_ack(rollback_database):
    connection, fixture = rollback_database
    request, _, lease, _, _, actor = fixture
    expected = harness.expected_start(connection, fixture)
    candidate, ack = harness.candidate(connection, fixture, expected)
    assert project(connection, actor, request.audio_id, expected) == (ObservationKind.ABSENT, None)
    assert project(connection, actor, request.audio_id, ack) == (ObservationKind.ABSENT, None)

    with harness.commands(connection, fixture) as command:
        harness.start(command, fixture, expected)
        assert project(connection, actor, request.audio_id, expected)[0] is ObservationKind.COMMITTED
        assert project(connection, actor, request.audio_id, ack) == (ObservationKind.ABSENT, None)
        command.acknowledge(lease, candidate)

    before = harness.lifecycle(connection)
    started = project(connection, actor, request.audio_id, expected)
    recorded = project(connection, actor, request.audio_id, ack)
    assert started[0] is recorded[0] is ObservationKind.COMMITTED
    assert started[1] <= recorded[1]
    assert harness.lifecycle(connection) == before
    projection = repr((started, recorded))
    for secret in ('B6_SYNTHETIC_PLAINTEXT_CANARY', str(lease.token), ack.content_hash, ack.binding_hash):
        assert secret not in projection


@pytest.mark.parametrize('field', ['attempt_id', 'execution_id', 'content_hash', 'binding_hash'])
def test_wrong_attempt_execution_or_digest_identity(rollback_database, field):
    connection, fixture = rollback_database
    request, _, _, _, _, actor = fixture
    _, ack = acknowledged(connection, fixture)
    if field.endswith('_id'):
        changed = replace(ack, key=replace(ack.key, **{field: uuid4()}))
    else:
        changed = replace(ack, **{field: '0' * 64})
    expected = ObservationKind.UNAVAILABLE if field == 'attempt_id' else ObservationKind.CONFLICT
    before = harness.lifecycle(connection)
    assert project(connection, actor, request.audio_id, changed) == (expected, None)
    assert project(connection, actor, request.audio_id, ack)[0] is ObservationKind.COMMITTED
    assert harness.lifecycle(connection) == before


def test_cross_consultation_projection_rejects_foreign_run_and_attempt(rollback_database):
    connection, fixture = rollback_database
    request, _, _, _, profile, actor = fixture
    _, ack = acknowledged(connection, fixture)
    other = prepare_execution(connection, profile=profile)
    other_request = other[0]
    changed = replace(ack, key=replace(ack.key, consultation_id=other_request.consultation_id))
    assert project(connection, actor, other_request.audio_id, changed) == (ObservationKind.UNAVAILABLE, None)
    assert project(connection, actor, other_request.audio_id, ack) == (ObservationKind.UNAVAILABLE, None)
    assert project(connection, actor, request.audio_id, ack)[0] is ObservationKind.COMMITTED


@pytest.mark.parametrize('revocation', ['requester', 'service', 'consultation-grant', 'audio-grant'])
def test_snapshot_uses_current_principal_and_grants(rollback_database, revocation):
    connection, fixture = rollback_database
    request, _, _, _, _, actor = fixture
    _, ack = acknowledged(connection, fixture)
    assert project(connection, actor, request.audio_id, ack)[0] is ObservationKind.COMMITTED
    if revocation in {'requester', 'service'}:
        principal = request.requested_by if revocation == 'requester' else actor
        change = sa.update(ReviewPrincipal).where(ReviewPrincipal.id == principal).values(active=False)
    elif revocation == 'consultation-grant':
        change = sa.delete(ConsultationGrant).where(
            ConsultationGrant.consultation_id == request.consultation_id,
            ConsultationGrant.principal_id == request.requested_by, ConsultationGrant.permission == 'edit',
        )
    else:
        change = sa.delete(AudioAccessGrant).where(
            AudioAccessGrant.audio_id == request.audio_id,
            AudioAccessGrant.principal_id == request.requested_by, AudioAccessGrant.permission == 'read',
        )
    assert connection.execute(change).rowcount == 1
    before = harness.lifecycle(connection)
    assert project(connection, actor, request.audio_id, ack) == (ObservationKind.UNAVAILABLE, None)
    assert harness.lifecycle(connection) == before


def test_historical_projection_after_terminalization(rollback_database):
    connection, fixture = rollback_database
    request, _, lease, _, _, actor = fixture
    expected, ack = acknowledged(connection, fixture)
    with harness.commands(connection, fixture) as command:
        command.require_cleanup = lambda *_: None
        command.auth.require_stop_proof = lambda *_: None
        # Fixture-only evidence. No provider or physical stop claim.
        command.recover_stopped(lease, SimpleNamespace(execution_id=expected.key.execution_id), actor)
    before = harness.lifecycle(connection)
    assert before[0][0].phase == 'terminal' and before[0][0].active_attempt_id is None
    assert project(connection, actor, request.audio_id, ack)[0] is ObservationKind.COMMITTED
    assert harness.lifecycle(connection) == before


def test_independent_empty_catalog_session_rejects_ddl_in_read_only(rollback_database):
    owner, _ = rollback_database
    # The owner's uncommitted schema is invisible on this physical connection.
    # The committed B6 suite exercises DML and row-lock controls on visible rows.
    with pytest.raises(DBAPIError) as raised, harness.fresh_transaction(owner.engine) as reader:
        reader.execute(sa.text('SET TRANSACTION READ ONLY'))
        assert reader.scalar(sa.text('SHOW transaction_read_only')) == 'on'
        reader.execute(sa.text('CREATE TABLE public.b6_readonly_denial_probe (id integer)'))
    assert raised.value.orig.pgcode == '25006'
