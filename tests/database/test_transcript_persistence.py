"""Prepared PostgreSQL storage acceptance. Never enabled by default pytest."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.database.models.v2.shared import ArtifactRevision, Consultation, SHARED_TABLES, V2Base
from app.database.models.v2.transcript import TranscriptSegmentRow
from app.domain.transcript_persistence import build_machine_bundle
from app.repositories.transcript_revision_repository import SQLTranscriptRepository
from migrations.preflight import SHARED, TRANSCRIPT, registered_metadata
from migrations.safety import TEST_DATABASE, engine_for, target_url, verify_connection
from migrations.workflow import run_migration
from tests.database.test_migrations import catalog, migration_connection, populate
from tests.database.test_shared import revision_values, seed
from tests.schema_comparison import default_schema_metadata
from tests.v2.test_transcript_persistence import context, evidence, transcript
from tests.v2.test_transcript_repository import records

pytestmark = pytest.mark.database


def definitions(connection):
    """Extend the old catalog projection for this migration's trigger/function bodies."""
    return tuple(connection.execute(sa.text("""
        SELECT 'trigger', t.tgname, pg_get_triggerdef(t.oid)
        FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND NOT t.tgisinternal
          AND (c.relname='transcript_segments' OR t.tgname IN ('transcript_profile','transcript_complete'))
        UNION ALL
        SELECT 'function', p.proname, pg_get_functiondef(p.oid)
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='public' AND p.proname IN
          ('acs_transcript_profile','acs_transcript_child','acs_transcript_complete')
        ORDER BY 1,2,3
    """)).tuples())


@pytest.fixture
def transcript_connection(migration_connection):
    connection = migration_connection
    before = catalog(connection), definitions(connection)
    transaction = connection.begin_nested()
    try:
        run_migration(connection, os.environ, "upgrade", target=TRANSCRIPT)
        yield connection
    finally:
        transaction.rollback()
    assert (catalog(connection), definitions(connection)) == before


def candidate(connection, *, empty=False):
    consultation, _, machine = seed(connection)
    audio = connection.scalar(sa.select(Consultation.audio_id).where(Consultation.id == consultation))
    result = transcript() if empty else transcript((0, 2000, " synthetic\n"), (1000, 3000, ""))
    return build_machine_bundle(result, revision=context(consultation_id=consultation, principal_id=machine),
                                source=evidence(audio_id=audio))


def append(connection, bundle):
    with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
        with session.begin():
            SQLTranscriptRepository(session).append_bundle(bundle)


def complete(connection):
    connection.execute(sa.text("SET CONSTRAINTS public.transcript_complete IMMEDIATE"))
    connection.execute(sa.text("SET CONSTRAINTS public.transcript_complete DEFERRED"))


def test_child_upgrade_equivalence_empty_downgrade_and_legacy_preservation(migration_connection):
    connection = migration_connection
    run_migration(connection, os.environ, "upgrade", target=SHARED)
    populate(connection)
    seed(connection)
    before, before_definitions = catalog(connection), definitions(connection)
    tables = [*registered_metadata().tables.values(),
              *(V2Base.metadata.tables["public." + name] for name in SHARED_TABLES)]
    rows = {table.name: connection.execute(table.select()).all() for table in tables}
    run_migration(connection, os.environ, "upgrade", target=TRANSCRIPT)
    marker = MigrationContext.configure(connection, opts={"version_table_schema": "public"})
    assert marker.get_current_heads() == (TRANSCRIPT,)
    after = catalog(connection), definitions(connection)
    run_migration(connection, os.environ, "upgrade", target=TRANSCRIPT)
    assert (catalog(connection), definitions(connection)) == after
    def include(obj, name, type_, reflected, compare_to):
        table = obj if type_ == "table" else getattr(obj, "table", None)
        return table is not None and table.name == "transcript_segments"
    comparison = MigrationContext.configure(connection, opts={"include_schemas": True,
        "compare_type": True, "compare_server_default": True, "include_object": include})
    assert not compare_metadata(comparison, default_schema_metadata(V2Base.metadata))
    inspector = sa.inspect(connection)
    assert inspector.get_pk_constraint("transcript_segments", schema="public")["constrained_columns"] == ["id"]
    assert {c["name"] for c in inspector.get_check_constraints("transcript_segments", schema="public")} == {
        c.name for c in TranscriptSegmentRow.__table__.constraints if isinstance(c, sa.CheckConstraint)}
    run_migration(connection, os.environ, "downgrade", target=SHARED)
    assert marker.get_current_heads() == (SHARED,)
    assert (catalog(connection), definitions(connection)) == (before, before_definitions)
    assert rows == {table.name: connection.execute(table.select()).all() for table in tables}
    run_migration(connection, os.environ, "upgrade", target=TRANSCRIPT)
    assert (catalog(connection), definitions(connection)) == after


@pytest.mark.parametrize("empty", [False, True])
def test_complete_bundle_round_trip_historical_scope_and_sealing(transcript_connection, empty):
    connection = transcript_connection
    bundle = candidate(connection, empty=empty)
    append(connection, bundle)
    complete(connection)
    with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
        repo = SQLTranscriptRepository(session)
        stored = repo.get_revision(bundle.revision.consultation_id, bundle.revision.revision_id)
        assert stored.content_hash == bundle.content_hash and stored.segments == bundle.segments
        assert repo.get_revision(uuid4(), bundle.revision.revision_id) is None
        assert repo.list_segments(uuid4(), bundle.revision.revision_id) == ()
        if not empty:
            assert repo.list_segments(bundle.revision.consultation_id, bundle.revision.revision_id,
                                      after_ordinal=0)[0].ordinal == 1
    _, children = records(bundle)
    extra = children[0] if children else dict(id=uuid4(), revision_id=bundle.revision.revision_id,
        consultation_id=bundle.revision.consultation_id, ordinal=0, source_index=0, start_ms=0, end_ms=1, text="synthetic")
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(TranscriptSegmentRow.__table__.insert().values(**extra))


@pytest.mark.parametrize("change", ["consultation", "kind", "ordinal", "source", "duration", "zero", "flags", "duplicate"])
def test_bad_child_references_and_intervals_refused(transcript_connection, change):
    connection = transcript_connection
    bundle = candidate(connection)
    parent, children = records(bundle)
    parent.pop("created_at")
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**parent))
        if change == "consultation": children[0]["consultation_id"] = uuid4()
        elif change == "kind": children[0]["revision_kind"] = "soap"
        elif change == "ordinal": children[0]["ordinal"] = 2
        elif change == "source": children[0]["source_index"] = 2
        elif change == "duration": children[0]["end_ms"] = 3001
        elif change == "zero": children[0]["end_ms"] = 0
        elif change == "flags": children[0]["flags"] = ["untrusted"]
        else: children[1]["ordinal"] = 0
        connection.execute(TranscriptSegmentRow.__table__.insert(), children)
        complete(connection)


@pytest.mark.parametrize("change", ["missing", "order", "source_duplicate", "warnings"])
def test_deferred_aggregate_rejects_incomplete_or_misordered_sets(transcript_connection, change):
    connection = transcript_connection
    bundle = candidate(connection)
    parent, children = records(bundle)
    parent.pop("created_at")
    if change == "missing": children.pop()
    elif change == "order": children[0]["start_ms"], children[1]["start_ms"] = 1000, 0
    elif change == "source_duplicate": children[1]["source_index"] = 0
    else: parent["payload"]["warnings"] = []
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**parent))
        connection.execute(TranscriptSegmentRow.__table__.insert(), children)
        complete(connection)
    assert connection.scalar(sa.select(sa.func.count()).select_from(ArtifactRevision).where(
        ArtifactRevision.id == bundle.revision.revision_id)) == 0


@pytest.mark.parametrize("payload", [
    {"segment_count": True}, {"segment_count": -1}, {"audio_duration_ms": 2**63},
    {"audio_duration_ms": 0}, {"language": " \t"}, {"transcript_storage": "unknown"},
    {"extra": True}, {"warnings": None},
    {"warnings": [{"code": "DIARIZATION_NOT_RUN", "ordinals": []},
                  {"code": "EMPTY_SEGMENT_TEXT", "ordinals": [1.0]}]},
])
def test_malformed_reserved_profile_refused(transcript_connection, payload):
    connection = transcript_connection
    parent, _ = records(candidate(connection))
    parent.pop("created_at")
    parent["payload"].update(payload)
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**parent))


@pytest.mark.parametrize("operation", ["UPDATE", "DELETE", "TRUNCATE"])
def test_history_mutations_refused(transcript_connection, operation):
    connection = transcript_connection
    append(connection, candidate(connection))
    complete(connection)
    sql = {"UPDATE": "UPDATE public.transcript_segments SET text='synthetic change'",
           "DELETE": "DELETE FROM public.transcript_segments", "TRUNCATE": "TRUNCATE public.transcript_segments"}[operation]
    with pytest.raises(DBAPIError, match="Immutable"), connection.begin_nested():
        connection.execute(sa.text(sql))


@pytest.mark.parametrize("empty", [False, True])
def test_populated_downgrade_refuses_even_zero_children(transcript_connection, empty):
    connection = transcript_connection
    append(connection, candidate(connection, empty=empty))
    complete(connection)
    before = catalog(connection), definitions(connection)
    with pytest.raises(Exception, match="suppressed"), connection.begin_nested():
        run_migration(connection, os.environ, "downgrade", target=SHARED)
    assert (catalog(connection), definitions(connection)) == before


def test_parent_and_partial_children_roll_back_as_one_unit(transcript_connection):
    connection = transcript_connection
    bundle = candidate(connection)
    parent, children = records(bundle)
    parent.pop("created_at")
    with pytest.raises(RuntimeError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**parent))
        connection.execute(TranscriptSegmentRow.__table__.insert().values(**children[0]))
        raise RuntimeError("Synthetic write failure")
    assert connection.scalar(sa.select(sa.func.count()).select_from(ArtifactRevision).where(
        ArtifactRevision.id == bundle.revision.revision_id)) == 0
    assert connection.scalar(sa.select(sa.func.count()).select_from(TranscriptSegmentRow)) == 0


def test_unprofiled_parent_cannot_receive_children(transcript_connection):
    connection = transcript_connection
    bundle = candidate(connection)
    parent, children = records(bundle)
    parent.pop("created_at")
    parent["payload"] = {}
    connection.execute(ArtifactRevision.__table__.insert().values(**parent))
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(TranscriptSegmentRow.__table__.insert().values(**children[0]))


def test_profile_requires_audio_binding(transcript_connection):
    connection = transcript_connection
    parent, _ = records(candidate(connection))
    parent.pop("created_at")
    parent["provenance"].pop("audio_identity")
    with pytest.raises(DBAPIError), connection.begin_nested():
        connection.execute(ArtifactRevision.__table__.insert().values(**parent))


def test_unicode_blank_warning_matches_database_validation(transcript_connection):
    connection = transcript_connection
    original = candidate(connection)
    bundle = build_machine_bundle(transcript((0, 1, "\u0085\u001c\u2007\u3000")),
        revision=original.revision, source=original.source)
    append(connection, bundle)
    complete(connection)


def test_upgrade_refuses_preexisting_reserved_key_before_any_ddl(migration_connection):
    connection = migration_connection
    run_migration(connection, os.environ, "upgrade", target=SHARED)
    consultation, _, machine = seed(connection)
    connection.execute(ArtifactRevision.__table__.insert().values(**revision_values(
        consultation, machine, payload={"transcript_storage": "preexisting"})))
    before = catalog(connection), definitions(connection)
    with pytest.raises(Exception, match="suppressed"), connection.begin_nested():
        run_migration(connection, os.environ, "upgrade", target=TRANSCRIPT)
    assert (catalog(connection), definitions(connection)) == before
    assert MigrationContext.configure(connection, opts={"version_table_schema": "public"}).get_current_heads() == (SHARED,)


@pytest.fixture
def committed_transcript_database(request):
    """Separate opt-in for actual outer commits and sessions; owned-object cleanup only."""
    if not request.config.getoption("--run-database") or os.environ.get("ACS_MIGRATION_TEST_COMMITTED_SCENARIOS") != TEST_DATABASE:
        pytest.skip("Separate committed transcript lifecycle authorization required")
    url = target_url(os.environ)
    engine = engine_for(url)
    try:
        with engine.connect() as owner:
            verify_connection(owner)
            owner.execute(sa.text("SELECT pg_advisory_lock(21402, 20)"))
            before = catalog(owner), definitions(owner)
            if before != ((("schema", "public", "", url.username),), ()):
                pytest.fail("Committed transcript cases require an empty catalog; no cleanup attempted.", pytrace=False)
            owner.commit()
            run_migration(owner, os.environ, "upgrade", target=TRANSCRIPT)
            bundle = candidate(owner)
            owned = catalog(owner), definitions(owner)
            owner.commit()
            try:
                yield engine, bundle
            finally:
                verify_connection(owner)
                if (catalog(owner), definitions(owner)) != owned:
                    pytest.fail("Unexpected catalog drift; transcript cleanup refused.", pytrace=False)
                owner.execute(sa.text("DROP TRIGGER transcript_complete ON public.artifact_revisions"))
                owner.execute(sa.text("DROP TRIGGER transcript_profile ON public.artifact_revisions"))
                owner.execute(sa.text("DROP TABLE public.transcript_segments"))
                for function in ("acs_transcript_complete", "acs_transcript_child", "acs_transcript_profile"):
                    owner.execute(sa.text(f"DROP FUNCTION public.{function}()"))
                for kind in ("transcript", "soap", "icd"):
                    owner.execute(sa.text(f"ALTER TABLE public.consultations DROP CONSTRAINT fk_head_{kind}"))
                for table in (*reversed(SHARED_TABLES), "soap_notes", "transcripts", "audio_files", "alembic_version"):
                    owner.execute(sa.text("DROP TABLE public." + table))
                for function in ("acs_consultation_update", "acs_revision_insert", "acs_principal_identity", "acs_shared_immutable"):
                    owner.execute(sa.text(f"DROP FUNCTION public.{function}()"))
                owner.execute(sa.text("DROP TYPE public.audiostatus"))
                owner.commit()
                assert (catalog(owner), definitions(owner)) == before
                owner.rollback()
    finally:
        engine.dispose()


def test_actual_commit_rejects_incomplete_parent(committed_transcript_database):
    engine, bundle = committed_transcript_database
    parent, _ = records(bundle)
    parent.pop("created_at")
    with pytest.raises(DBAPIError):
        with engine.begin() as connection:
            verify_connection(connection)
            connection.execute(ArtifactRevision.__table__.insert().values(**parent))
    with engine.connect() as connection:
        verify_connection(connection)
        assert connection.scalar(sa.select(sa.func.count()).select_from(ArtifactRevision)) == 0


@pytest.mark.parametrize("empty", [False, True])
def test_actual_committed_set_rejects_append(committed_transcript_database, empty):
    engine, bundle = committed_transcript_database
    if empty:
        bundle = build_machine_bundle(transcript(), revision=bundle.revision, source=bundle.source)
    with engine.begin() as connection:
        verify_connection(connection)
        append(connection, bundle)
    with pytest.raises(DBAPIError):
        with engine.begin() as connection:
            verify_connection(connection)
            connection.execute(TranscriptSegmentRow.__table__.insert().values(
                id=uuid4(), revision_id=bundle.revision.revision_id,
                consultation_id=bundle.revision.consultation_id, ordinal=len(bundle.segments),
                source_index=len(bundle.segments), start_ms=0, end_ms=1, text="synthetic"))


def test_two_writers_commit_one_complete_immutable_set(committed_transcript_database):
    engine, bundle = committed_transcript_database
    barrier = Barrier(2)
    def writer():
        try:
            with engine.begin() as connection:
                verify_connection(connection)
                barrier.wait(timeout=10)
                append(connection, bundle)
            return "stored"
        except DBAPIError as error:
            assert getattr(error.orig, "pgcode", None) in {"23505", "23514"}
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(writer) for _ in range(2)]
        assert sorted(f.result(timeout=40) for f in futures) == ["conflict", "stored"]
    with engine.connect() as connection:
        verify_connection(connection)
        with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
            stored = SQLTranscriptRepository(session).get_revision(bundle.revision.consultation_id, bundle.revision.revision_id)
            assert stored.content_hash == bundle.content_hash
    _, rows = records(bundle)
    with pytest.raises(DBAPIError):
        with engine.begin() as connection:
            verify_connection(connection)
            connection.execute(TranscriptSegmentRow.__table__.insert().values(**(rows[0] | {"id": uuid4(), "ordinal": 2})))
