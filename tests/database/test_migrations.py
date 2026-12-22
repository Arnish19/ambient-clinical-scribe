"""Opt-in dedicated-database migration tests; every scenario rolls back its DDL."""
import os
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.runtime.migration import MigrationContext

from migrations.preflight import (BASELINE, compare_shapes, inspect_schema,
                                  registered_metadata, table_signature, verify_revision)
from migrations.safety import (MigrationSafetyError, engine_for, target_url,
                               verify_connection)
from migrations.workflow import adopt_on_connection, run_migration

pytestmark = pytest.mark.database


def catalog(connection):
    """Catalog-only evidence; no application rows or secrets are returned."""
    return tuple(connection.execute(sa.text("""
        SELECT 'schema', n.nspname, '', pg_get_userbyid(n.nspowner)::text
        FROM pg_namespace n WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT 'relation', n.nspname, c.relname, c.relkind::text
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT 'type', n.nspname, t.typname, t.typtype::text
        FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT 'function', n.nspname, p.proname, pg_get_function_identity_arguments(p.oid)
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT 'column', n.nspname, c.relname || '.' || a.attname,
               format_type(a.atttypid,a.atttypmod) || ':' || a.attnotnull::text
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
          AND a.attnum > 0 AND NOT a.attisdropped
        UNION ALL
        SELECT 'constraint', n.nspname, c.relname || '.' || k.conname,
               pg_get_constraintdef(k.oid)
        FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT 'enum', n.nspname, t.typname || '.' || e.enumlabel, e.enumsortorder::text
        FROM pg_enum e JOIN pg_type t ON t.oid=e.enumtypid
        JOIN pg_namespace n ON n.oid=t.typnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT 'default', n.nspname, c.relname || '.' || a.attname,
               pg_get_expr(d.adbin, d.adrelid)
        FROM pg_attrdef d JOIN pg_class c ON c.oid=d.adrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=d.adnum
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        UNION ALL
        SELECT 'index', n.nspname, c.relname, pg_get_indexdef(c.oid)
        FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        ORDER BY 1,2,3,4
    """)).tuples())


@pytest.fixture
def migration_connection(request):
    if not request.config.getoption("--run-database"):
        pytest.skip("Explicit migration database opt-in required")
    try:
        url = target_url(os.environ)
    except MigrationSafetyError:
        pytest.fail("Explicit designated migration test configuration required.", pytrace=False)
    engine = engine_for(url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                verify_connection(connection)
                connection.execute(sa.text("SELECT pg_advisory_xact_lock(21402, 20)"))
                before = catalog(connection)
                if before != (("schema", "public", "", url.username),):
                    pytest.fail("Migration harness requires an empty user catalog; no cleanup attempted.", pytrace=False)
                yield connection
            finally:
                transaction.rollback()
            with connection.begin():
                assert catalog(connection) == before, "Catalog changed after scenario rollback"
    except Exception:
        # Do not let DBAPI exceptions or pytest introspection disclose target values.
        pytest.fail("Isolated migration verification failed; database details suppressed.", pytrace=False)
    finally:
        engine.dispose()


def populate(connection):
    tables = registered_metadata().tables
    audio, transcript, soap = uuid4(), uuid4(), uuid4()
    connection.execute(tables["audio_files"].insert().values(
        id=audio, original_filename="synthetic.wav", stored_filename=f"{audio}.wav",
        file_path="/synthetic/unused.wav", file_size=1, content_type="audio/wav"))
    connection.execute(tables["transcripts"].insert().values(
        id=transcript, audio_id=audio, transcript="Synthetic migration fixture."))
    connection.execute(tables["soap_notes"].insert().values(
        id=soap, transcript_id=transcript, soap_json={"fixture": "synthetic"}))
    return {name: connection.execute(table.select()).all() for name, table in tables.items()}


def adoption(connection, **kwargs):
    url = target_url(os.environ)
    return adopt_on_connection(connection, os.environ, target=url.database,
        confirmation=f"ADOPT {url.database} {BASELINE}", **kwargs)


def test_fresh_upgrade_equivalence_and_idempotency(migration_connection):
    connection = migration_connection
    verify_revision()
    run_migration(connection, os.environ, "upgrade")
    assert MigrationContext.configure(connection, opts={"version_table_schema": "public"}).get_current_heads() == (BASELINE,)
    metadata = sa.MetaData()
    metadata.reflect(connection, schema="public", only=sorted(registered_metadata().tables))
    assert not compare_shapes(
        {t.name: table_signature(t) for t in registered_metadata().sorted_tables},
        {t.name: table_signature(t) for t in metadata.sorted_tables})
    enum = sa.inspect(connection).get_enums(schema="public")
    assert [(e["name"], e["labels"]) for e in enum] == [
        ("audiostatus", ["UPLOADED", "TRANSCRIBING", "COMPLETED", "FAILED"])]
    before = catalog(connection)
    run_migration(connection, os.environ, "upgrade")
    assert catalog(connection) == before
    run_migration(connection, os.environ, "downgrade")
    assert sa.inspect(connection).get_table_names(schema="public") == ["alembic_version"]
    assert not sa.inspect(connection).get_enums(schema="public")
    run_migration(connection, os.environ, "upgrade")
    assert catalog(connection) == before


def test_populated_downgrade_refuses(migration_connection):
    connection = migration_connection
    run_migration(connection, os.environ, "upgrade")
    rows = populate(connection)
    before = catalog(connection)
    with connection.begin_nested(), pytest.raises(Exception, match="details suppressed"):
        run_migration(connection, os.environ, "downgrade")
    assert catalog(connection) == before
    assert rows == {n: connection.execute(t.select()).all() for n,t in registered_metadata().tables.items()}


def test_compatible_adoption_preserves_data_and_legacy(migration_connection):
    connection = migration_connection
    registered_metadata().create_all(connection)
    rows = populate(connection)
    connection.execute(sa.text("CREATE TABLE public.audio (id integer PRIMARY KEY)"))
    connection.execute(sa.text("INSERT INTO public.audio VALUES (7)"))
    assert inspect_schema(connection, allow_legacy_audio=True)["schema_compatible"]
    before = catalog(connection)
    assert adoption(connection, allow_legacy_audio=True)["stamped"]
    assert MigrationContext.configure(connection, opts={"version_table_schema": "public"}).get_current_revision() == BASELINE
    assert rows == {n: connection.execute(t.select()).all() for n,t in registered_metadata().tables.items()}
    assert connection.scalar(sa.text("SELECT id FROM public.audio")) == 7
    # Only Alembic's marker table and its backing objects may be added.
    assert set(before).issubset(set(catalog(connection)))
    assert all("alembic_version" in row[2] for row in set(catalog(connection)) - set(before))


@pytest.mark.parametrize("ddl,reason", [
    ("ALTER TABLE public.transcripts ALTER COLUMN language DROP NOT NULL", "columns differs"),
    ("ALTER TABLE public.transcripts ALTER COLUMN language TYPE varchar(12)", "columns differs"),
    ("ALTER TABLE public.transcripts ALTER COLUMN language SET DEFAULT 'en'", "columns differs"),
    ("ALTER TABLE public.transcripts ADD COLUMN unexpected integer", "columns differs"),
    ("CREATE INDEX unexpected_index ON public.transcripts (language)", "indexes differs"),
    ("ALTER TABLE public.transcripts DROP CONSTRAINT transcripts_audio_id_fkey", "foreign_keys differs"),
    ("ALTER TABLE public.transcripts DROP CONSTRAINT transcripts_audio_id_key", "unique_constraints differs"),
    ("ALTER TABLE public.soap_notes DROP CONSTRAINT soap_notes_pkey", "primary_key differs"),
    ("ALTER TYPE public.audiostatus ADD VALUE 'UNEXPECTED'", "Enum definitions differ"),
])
def test_drift_prevents_stamp(migration_connection, ddl, reason):
    connection = migration_connection
    registered_metadata().create_all(connection)
    # Establish a compatible control so unrelated catalog rejection cannot make
    # every negative case pass for the wrong reason.
    assert inspect_schema(connection)["schema_compatible"]
    connection.execute(sa.text(ddl))
    before = catalog(connection)
    with pytest.raises(MigrationSafetyError, match=reason):
        adoption(connection)
    assert catalog(connection) == before
    assert not sa.inspect(connection).has_table("alembic_version", schema="public")
