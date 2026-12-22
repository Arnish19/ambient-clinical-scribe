"""Prepared PostgreSQL acceptance cases. Never enabled by default pytest."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from app.database.models.v2.shared import (ArtifactRevision, Consultation, ReviewPrincipal, AuditEvent, MutationReceipt,
                                          SHARED_TABLES, V2Base)
from app.domain.revisions import (CONTENT_HASH_VERSION, IdempotencyConflict, VersionConflict,
                                  content_hash, decide_save, receipt_replay)
from app.repositories.shared_repository import SQLSharedRepository
from migrations.preflight import BASELINE, SHARED, registered_metadata
from migrations.safety import TEST_DATABASE, engine_for, target_url, verify_connection
from migrations.workflow import run_migration
from tests.database.test_migrations import migration_connection, catalog, populate
from tests.schema_comparison import default_schema_metadata

pytestmark = pytest.mark.database


def seed(connection):
    human, machine, audio, consultation = (uuid4() for _ in range(4))
    connection.execute(ReviewPrincipal.__table__.insert(), [
        dict(id=human, issuer="synthetic", subject=str(human), display_name="Fixture human", kind="human"),
        dict(id=machine, issuer="synthetic", subject=str(machine), display_name="Fixture machine", kind="service"),
    ])
    connection.execute(registered_metadata().tables["audio_files"].insert().values(
        id=audio, original_filename="synthetic.wav", stored_filename=str(audio), file_path="/synthetic/unused",
        file_size=1, content_type="audio/wav"))
    connection.execute(Consultation.__table__.insert().values(id=consultation, audio_id=audio,
                       created_by=human, mode="clinical"))
    return consultation, human, machine


def revision_values(consultation, machine, **changes):
    return dict(dict(id=uuid4(), consultation_id=consultation, kind="transcript", sequence=1,
                created_by=machine, creator_kind="service", origin="ai", content_hash="a" * 64,
                payload={"fixture": "synthetic envelope only"}, provenance={"fixture": True}), **changes)


@pytest.fixture
def shared_connection(migration_connection):
    run_migration(migration_connection, os.environ, "upgrade", target=SHARED)
    return migration_connection


def test_shared_fresh_upgrade_empty_downgrade_and_v1_preservation(migration_connection):
    connection = migration_connection
    run_migration(connection, os.environ, "upgrade")
    rows = populate(connection)
    baseline_catalog = catalog(connection)
    run_migration(connection, os.environ, "upgrade", target=SHARED)
    marker = MigrationContext.configure(connection, opts={"version_table_schema": "public"})
    assert marker.get_current_heads() == (SHARED,)
    before = catalog(connection)
    run_migration(connection, os.environ, "upgrade", target=SHARED)
    assert marker.get_current_heads() == (SHARED,)
    assert catalog(connection) == before
    def include_object(obj, name, type_, reflected, compare_to):
        table = obj if type_ == "table" else getattr(obj, "table", None)
        return table is not None and table.name in SHARED_TABLES

    context = MigrationContext.configure(connection, opts={
        "include_schemas": True, "compare_type": True, "compare_server_default": True,
        "include_object": include_object})
    from tests.revision_metadata import before_processing
    assert not compare_metadata(context, default_schema_metadata(before_processing(V2Base.metadata)))
    inspector = sa.inspect(connection)
    for name in SHARED_TABLES:
        expected = V2Base.metadata.tables["public." + name]
        assert inspector.get_pk_constraint(name, schema="public")["constrained_columns"] == [c.name for c in expected.primary_key]
        assert {c["name"] for c in inspector.get_check_constraints(name, schema="public")} == {
            c.name for c in expected.constraints if isinstance(c, sa.CheckConstraint)}
    run_migration(connection, os.environ, "downgrade", target=BASELINE)
    assert marker.get_current_heads() == (BASELINE,)
    assert catalog(connection) == baseline_catalog
    assert rows == {name: connection.execute(table.select()).all() for name, table in registered_metadata().tables.items()}


def test_shared_populated_downgrade_refusal(shared_connection):
    connection = shared_connection
    seed(connection)
    before = catalog(connection)
    with pytest.raises(Exception, match="suppressed"):
        run_migration(connection, os.environ, "downgrade", target=BASELINE)
    assert catalog(connection) == before


@pytest.mark.parametrize("change", [
    {"origin": "human"}, {"creator_kind": "human"}, {"sequence": 0},
    {"sequence": 2}, {"kind": "soap"}, {"kind": "icd"},
    {"content_hash": "invalid"}, {"payload": {"segments": []}},
    {"parent_revision_id": uuid4()}, {"consultation_id": uuid4()},
    {"hash_version": "unreviewed"},
])
def test_shared_invalid_revision_refused(shared_connection, change):
    connection = shared_connection
    consultation, human, machine = seed(connection)
    values = revision_values(consultation, machine)
    values.update(change)
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**values))


def test_cross_consultation_parent_and_source_refused(shared_connection):
    connection = shared_connection
    first, _, machine = seed(connection)
    second, _, other_machine = seed(connection)
    initial = revision_values(first, machine)
    connection.execute(ArtifactRevision.__table__.insert().values(**initial))
    for change in ({"parent_revision_id": initial["id"]},
                   {"kind": "soap", "source_transcript_id": initial["id"]}):
        values = revision_values(second, other_machine)
        values.update(change)
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(ArtifactRevision.__table__.insert().values(**values))


def test_soap_icd_typed_lineage_and_mismatched_source_refusal(shared_connection):
    connection = shared_connection
    consultation, _, machine = seed(connection)
    first = revision_values(consultation, machine)
    second = {**revision_values(consultation, machine), "sequence": 2, "parent_revision_id": first["id"]}
    connection.execute(ArtifactRevision.__table__.insert().values(**first))
    connection.execute(ArtifactRevision.__table__.insert().values(**second))
    soap = {**revision_values(consultation, machine), "kind": "soap", "source_transcript_id": first["id"]}
    connection.execute(ArtifactRevision.__table__.insert().values(**soap))
    icd = {**revision_values(consultation, machine), "kind": "icd",
           "source_soap_id": soap["id"], "source_transcript_id": second["id"]}
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**icd))
    icd["source_transcript_id"] = first["id"]
    connection.execute(ArtifactRevision.__table__.insert().values(**icd))


@pytest.mark.parametrize("statement,reason", [
    ("UPDATE public.artifact_revisions SET payload='{}'::jsonb", "Immutable shared history"),
    ("DELETE FROM public.artifact_revisions", "Immutable shared history"),
    ("TRUNCATE public.artifact_revisions, public.consultations, public.consultation_grants, public.audit_events, public.mutation_receipts", "Immutable shared history"),
    ("UPDATE public.consultations SET mode='demo'", "Consultation identity is immutable"),
    ("UPDATE public.consultations SET version=version+2", "Invalid consultation version"),
    ("UPDATE public.review_principals SET subject='replacement'", "Principal identity is immutable"),
])
def test_immutability_and_version_guards(shared_connection, statement, reason):
    connection = shared_connection
    consultation, _, machine = seed(connection)
    connection.execute(ArtifactRevision.__table__.insert().values(**revision_values(consultation, machine)))
    with pytest.raises(DBAPIError, match=reason), connection.begin_nested():
        connection.execute(sa.text(statement))


def test_atomic_rollback_and_head_conflict(shared_connection):
    connection = shared_connection
    consultation, _, machine = seed(connection)
    values = revision_values(consultation, machine)
    with pytest.raises(RuntimeError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**values))
        connection.execute(Consultation.__table__.update().where(Consultation.id == consultation).values(
            transcript_head_id=values["id"], version=2))
        raise RuntimeError("Synthetic publication failure")
    assert connection.scalar(sa.select(sa.func.count()).select_from(ArtifactRevision)) == 0
    assert connection.scalar(sa.select(Consultation.version).where(Consultation.id == consultation)) == 1
    connection.execute(ArtifactRevision.__table__.insert().values(**values))
    with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
        repository = SQLSharedRepository(session)
        assert repository.advance_head(consultation, "transcript", values["id"], 1) == 2
        with pytest.raises(VersionConflict):
            repository.advance_head(consultation, "transcript", values["id"], 1)


def test_duplicate_audio_and_principal_identity_refused(shared_connection):
    connection = shared_connection
    consultation, human, machine = seed(connection)
    audio = connection.scalar(sa.select(Consultation.audio_id).where(Consultation.id == consultation))
    for statement in (
        Consultation.__table__.insert().values(id=uuid4(), audio_id=audio, created_by=human, mode="clinical"),
        ReviewPrincipal.__table__.insert().values(id=uuid4(), issuer="synthetic", subject=str(human), display_name="Duplicate", kind="human"),
    ):
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(statement)


def test_audio_binding_matches_source_and_cannot_be_rebound(shared_connection):
    connection = shared_connection
    consultation, _, machine = seed(connection)
    audio = connection.scalar(sa.select(Consultation.audio_id).where(Consultation.id == consultation))
    binding = {"audio_id": str(audio), "sha256": "a" * 64, "byte_length": 1, "binding_origin": "synthetic"}
    candidate = revision_values(consultation, machine, provenance={"audio_identity": {**binding, "audio_id": str(uuid4())}})
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**candidate))
    candidate["provenance"] = {"audio_identity": binding}
    connection.execute(ArtifactRevision.__table__.insert().values(**candidate))
    for provenance in ({}, {"audio_identity": {**binding, "sha256": "b" * 64}}):
        next_revision = revision_values(consultation, machine, sequence=2, parent_revision_id=candidate["id"], provenance=provenance)
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(ArtifactRevision.__table__.insert().values(**next_revision))


def test_machine_initial_human_child_and_duplicate_sequence(shared_connection):
    connection = shared_connection
    consultation, human, machine = seed(connection)
    first = revision_values(consultation, machine)
    connection.execute(ArtifactRevision.__table__.insert().values(**first))
    duplicate = {**first, "id": uuid4()}
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**duplicate))
    child = revision_values(consultation, human, creator_kind="human", origin="human",
                            sequence=2, parent_revision_id=first["id"])
    connection.execute(ArtifactRevision.__table__.insert().values(**child))
    connection.execute(ReviewPrincipal.__table__.update().where(ReviewPrincipal.id == machine).values(active=False))
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**revision_values(
            consultation, machine, sequence=3, parent_revision_id=child["id"])))


@pytest.mark.parametrize("head,foreign", [("transcript", True), ("soap", False), ("icd", False)])
def test_typed_head_rejects_wrong_consultation_or_kind(shared_connection, head, foreign):
    connection = shared_connection
    consultation, _, machine = seed(connection)
    other, _, _ = seed(connection)
    candidate = revision_values(consultation, machine)
    connection.execute(ArtifactRevision.__table__.insert().values(**candidate))
    with pytest.raises(DBAPIError, match="fk_head_" + head), connection.begin_nested():
        connection.execute(Consultation.__table__.update().where(
            Consultation.id == (other if foreign else consultation)).values(
                {head + "_head_id": candidate["id"], "version": 2}))


def test_consultation_initial_version_and_forward_source_refused(shared_connection):
    connection = shared_connection
    consultation, human, machine = seed(connection)
    audio = connection.scalar(sa.select(Consultation.audio_id).where(Consultation.id == consultation))
    with pytest.raises(DBAPIError, match="start at version one"), connection.begin_nested():
        connection.execute(Consultation.__table__.insert().values(
            id=uuid4(), audio_id=audio, created_by=human, mode="clinical", version=5))
    transcript = revision_values(consultation, machine, source_transcript_id=None)
    soap = revision_values(consultation, machine, kind="soap", source_transcript_id=transcript["id"])
    with pytest.raises(DBAPIError, match="Transcript source must already exist"), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values([soap, transcript]))


@pytest.mark.parametrize("name", ["audit_events", "mutation_receipts"])
@pytest.mark.parametrize("operation", ["UPDATE", "DELETE", "TRUNCATE"])
def test_other_immutable_history_tables(shared_connection, name, operation):
    connection = shared_connection
    consultation, human, machine = seed(connection)
    if name == "audit_events":
        connection.execute(AuditEvent.__table__.insert().values(consultation_id=consultation,
            actor_id=human, action="synthetic", target_type="consultation", target_id=consultation,
            request_id=uuid4(), consultation_version=1, safe_metadata={}))
        field = "safe_metadata"
    else:
        connection.execute(MutationReceipt.__table__.insert().values(consultation_id=consultation,
            scope_key=consultation, principal_id=human, route_scope="synthetic", idempotency_key="intent",
            request_hash="a"*64, result_ids={}, resulting_version=1, status_code=201))
        field = "result_ids"
    statement = {"UPDATE": f"UPDATE public.{name} SET {field}='{{}}'::jsonb",
                 "DELETE": f"DELETE FROM public.{name}", "TRUNCATE": f"TRUNCATE public.{name}"}[operation]
    with pytest.raises(DBAPIError, match="Immutable shared history"), connection.begin_nested():
        connection.execute(sa.text(statement))


def test_scoped_receipt_uniqueness(shared_connection):
    connection = shared_connection
    consultation, human, _ = seed(connection)
    values = dict(consultation_id=consultation, scope_key=consultation, principal_id=human,
                  route_scope="synthetic", idempotency_key="intent", request_hash="a"*64,
                  result_ids={}, resulting_version=1, status_code=201)
    connection.execute(MutationReceipt.__table__.insert().values(**values))
    with pytest.raises(DBAPIError, match="uq_receipt_intent"), connection.begin_nested():
        connection.execute(MutationReceipt.__table__.insert().values(**{**values, "request_hash": "b"*64}))
    with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
        repository = SQLSharedRepository(session)
        assert repository.receipt(consultation, human, "synthetic", "intent").request_hash == "a"*64
        assert repository.receipt(consultation, human, "other-route", "intent") is None
        assert repository.receipt(uuid4(), human, "synthetic", "intent") is None


def test_canonical_hash_noop_and_receipt_database_roundtrip(shared_connection):
    connection = shared_connection
    consultation, human, machine = seed(connection)
    document = {"kind": "transcript", "payload": {"fixture": "canonical metadata"},
                "audio_identity": None, "segments": [], "speakers": [], "items": []}
    digest = content_hash(document)
    candidate = revision_values(consultation, machine, payload=document["payload"], content_hash=digest)
    connection.execute(ArtifactRevision.__table__.insert().values(**candidate))
    with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
        repository = SQLSharedRepository(session)
        stored = repository.revision(consultation, candidate["id"])
        assert stored.hash_version == CONTENT_HASH_VERSION
        assert stored.content_hash == content_hash({**document, "payload": stored.payload}, version=stored.hash_version)
        assert repository.advance_head(consultation, "transcript", stored.id, 1) == 2
        changed, version = decide_save(2, 2, stored.content_hash, content_hash(document))
        assert (changed, version) == (False, 2)
        repository.append(MutationReceipt(consultation_id=consultation, scope_key=consultation,
            principal_id=human, route_scope="synthetic_noop", idempotency_key="noop",
            request_hash=digest, result_ids={"revision_id": str(stored.id)}, resulting_version=version, status_code=200))
        receipt = repository.receipt(consultation, human, "synthetic_noop", "noop")
        assert receipt_replay(receipt.request_hash, digest)
        with pytest.raises(IdempotencyConflict):
            receipt_replay(receipt.request_hash, "b" * 64)
        assert session.scalar(sa.select(Consultation.version).where(Consultation.id == consultation)) == 2
        assert session.scalar(sa.select(sa.func.count()).select_from(ArtifactRevision)) == 1


@pytest.fixture
def committed_shared_database(request):
    """Separate explicit opt-in: committed test-owned DDL for multi-session tests.

    Empty-catalog proof + session advisory lock establish ownership before CREATE.
    Cleanup checks the exact created catalog, then drops only recorded objects.
    Unexpected catalog changes refuse cleanup; no CASCADE or database recreation.
    """
    if not request.config.getoption("--run-database"):
        pytest.skip("Database opt-in required")
    if os.environ.get("ACS_MIGRATION_TEST_COMMITTED_SCENARIOS") != TEST_DATABASE:
        pytest.skip("Explicit committed-scenario confirmation required")
    url = target_url(os.environ)
    engine = engine_for(url)
    created = False
    try:
        with engine.connect() as owner:
            verify_connection(owner)
            owner.execute(sa.text("SELECT pg_advisory_lock(21402, 20)"))
            before = catalog(owner)
            if before != (("schema", "public", "", url.username),):
                pytest.fail("Committed scenarios require an empty user catalog; no cleanup attempted.", pytrace=False)
            owner.commit()
            run_migration(owner, os.environ, "upgrade", target=SHARED)
            consultation, _, machine = seed(owner)
            candidate = revision_values(consultation, machine)
            owner.execute(ArtifactRevision.__table__.insert().values(**candidate))
            owned_catalog = catalog(owner)
            owner.commit()
            created = True
            try:
                yield engine, consultation, candidate["id"]
            finally:
                if created:
                    verify_connection(owner)
                    if catalog(owner) != owned_catalog:
                        pytest.fail("Unexpected committed catalog change; cleanup refused.", pytrace=False)
                    for kind in ("transcript", "soap", "icd"):
                        owner.execute(sa.text(f"ALTER TABLE public.consultations DROP CONSTRAINT fk_head_{kind}"))
                    for table in (*reversed(SHARED_TABLES), "soap_notes", "transcripts", "audio_files", "alembic_version"):
                        owner.execute(sa.text("DROP TABLE public." + table))
                    for function in ("acs_consultation_update", "acs_revision_insert", "acs_principal_identity", "acs_shared_immutable"):
                        owner.execute(sa.text(f"DROP FUNCTION public.{function}()"))
                    owner.execute(sa.text("DROP TYPE public.audiostatus"))
                    owner.commit()
                    assert catalog(owner) == before
                    owner.rollback()
    finally:
        engine.dispose()


def test_two_sessions_one_expected_version_has_one_winner(committed_shared_database):
    engine, consultation, candidate = committed_shared_database
    start = Barrier(2)

    def writer():
        with engine.connect() as connection:
            verify_connection(connection)
            with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
                start.wait(timeout=10)
                try:
                    version = SQLSharedRepository(session).advance_head(consultation, "transcript", candidate, 1)
                    session.commit()
                    connection.commit()
                    return version
                except VersionConflict:
                    session.rollback()
                    connection.rollback()
                    return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(writer) for _ in range(2)]
        results = [future.result(timeout=20) for future in futures]
    assert sorted(map(str, results)) == ["2", "conflict"]
