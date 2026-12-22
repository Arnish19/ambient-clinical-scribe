"""Read-only V1 adoption comparison. Never upgrades, stamps, or reads clinical rows."""
import argparse
import os
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations.safety import MigrationSafetyError, engine_for, target_url, verify_connection

BASELINE = "002b0_v1_baseline"
SHARED = "002b1_shared_foundation"
TRANSCRIPT = "002b2_transcript_segments"
PROCESSING = "002b4_processing_intent"
EXECUTION = "002b5_attempt_execution"
REVIEW = "0030_review_icd_items"
ROOT = Path(__file__).resolve().parents[1]
TABLES = {"audio_files", "transcripts", "soap_notes"}


def verify_revision():
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    revision = scripts.get_revision(BASELINE)
    child = scripts.get_revision(SHARED)
    transcript = scripts.get_revision(TRANSCRIPT)
    processing = scripts.get_revision(PROCESSING)
    execution = scripts.get_revision(EXECUTION)
    review = scripts.get_revision(REVIEW)
    if (scripts.get_heads() != [REVIEW] or review is None or execution is None or processing is None or revision is None or child is None or transcript is None
            or revision.down_revision is not None or revision.dependencies):
        raise MigrationSafetyError("Baseline revision graph mismatch.")
    if revision.module.revision != BASELINE:
        raise MigrationSafetyError("Baseline revision identity mismatch.")
    if (child.down_revision != BASELINE or child.dependencies or child.module.revision != SHARED
            or transcript.down_revision != SHARED or transcript.dependencies
            or transcript.module.revision != TRANSCRIPT
            or processing.down_revision != TRANSCRIPT or processing.dependencies
            or processing.module.revision != PROCESSING
            or execution.down_revision != PROCESSING or execution.dependencies or execution.module.revision != EXECUTION
            or review.down_revision != EXECUTION or review.dependencies or review.module.revision != REVIEW
            or {r.revision for r in scripts.walk_revisions()} != {BASELINE, SHARED, TRANSCRIPT, PROCESSING, EXECUTION, REVIEW}):
        raise MigrationSafetyError("Reviewed shared revision chain mismatch.")


def registered_metadata():
    from app.database import models  # noqa: F401
    from app.database.base import Base

    if set(Base.metadata.tables) != TABLES:
        raise MigrationSafetyError("Registered V1 metadata changed; review baseline first.")
    return Base.metadata


def table_signature(table):
    """Semantic shape; constraint names and column order are not ORM contracts."""
    columns = {}
    for column in table.columns:
        kind = column.type
        type_shape = str(kind.compile(dialect=postgresql.dialect()))
        if isinstance(kind, sa.Enum):
            type_shape = ("enum", kind.schema or "public", kind.name, tuple(kind.enums))
        columns[column.name] = (
            type_shape, column.nullable,
            str(column.server_default.arg) if column.server_default is not None
            and hasattr(column.server_default, "arg") else None,
            column.identity is not None, column.computed is not None,
        )
    fks = set()
    for fk in table.foreign_key_constraints:
        fks.add((tuple(c.name for c in fk.columns), tuple(
            (e.column.table.schema or "public", e.column.table.name, e.column.name)
            for e in fk.elements), fk.onupdate, fk.ondelete,
            bool(fk.deferrable), fk.initially or "IMMEDIATE", fk.match or "SIMPLE"))
    unique = {(tuple(c.name for c in item.columns), bool(item.deferrable),
               item.initially or "IMMEDIATE",
               bool(item.dialect_options["postgresql"].get("nulls_not_distinct")))
              for item in table.constraints if isinstance(item, sa.UniqueConstraint)}
    indexes = {str(sa.schema.CreateIndex(index).compile(dialect=postgresql.dialect()))
               for index in table.indexes
               if not index.info.get("duplicates_constraint")}
    checks = {str(item.sqltext) for item in table.constraints
              if isinstance(item, sa.CheckConstraint)}
    return {"columns": columns, "primary_key": (
                tuple(c.name for c in table.primary_key),
                bool(table.primary_key.deferrable), table.primary_key.initially or "IMMEDIATE"),
            "foreign_keys": fks, "unique_constraints": unique,
            "indexes": indexes, "checks": checks}


def compare_shapes(expected, observed):
    """Return safe category-only diagnostics, never defaults or object contents."""
    differences = []
    if set(expected) != set(observed):
        differences.append("table set differs")
    for name in sorted(set(expected) & set(observed)):
        for category in expected[name]:
            if expected[name][category] != observed[name][category]:
                differences.append(f"{name}: {category} differs")
    return differences


def inspect_schema(connection, *, allow_legacy_audio=False):
    inspector = sa.inspect(connection)
    tables = set(inspector.get_table_names(schema="public"))
    legacy = "audio" in tables
    # A version table is evidence of prior adoption, not permission to overwrite it.
    if "alembic_version" in tables:
        raise MigrationSafetyError("Existing Alembic version table: adoption refused.")
    extras = tables - TABLES - {"audio"}
    if extras or (legacy and not allow_legacy_audio):
        raise MigrationSafetyError("Unexpected tables or unacknowledged legacy audio.")
    if inspector.get_view_names(schema="public") or inspector.get_materialized_view_names(schema="public"):
        raise MigrationSafetyError("Unexpected views in adoption namespace.")
    if inspector.get_sequence_names(schema="public"):
        raise MigrationSafetyError("Unexpected sequences in adoption namespace.")
    if inspector.get_foreign_table_names(schema="public"):
        raise MigrationSafetyError("Unexpected foreign tables in adoption namespace.")
    enums = {(item["schema"], item["name"], tuple(item["labels"]))
             for item in inspector.get_enums(schema="public")}
    if enums != {("public", "audiostatus", ("UPLOADED", "TRANSCRIBING", "COMPLETED", "FAILED"))}:
        raise MigrationSafetyError("Enum definitions differ from V1 baseline.")
    # Reflection cannot prove constraint validation, trigger or RLS behavior.
    # Refuse these additional behaviors instead of reporting false equivalence.
    # PostgreSQL 18 records ordinary NOT NULL constraints as contype 'n'.
    # Column nullability is still compared below, independently of this gate.
    unexpected = connection.scalar(sa.text("""
        SELECT EXISTS (
          SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 'public'
          AND c.relname IN ('audio_files', 'transcripts', 'soap_notes')
          AND (c.relrowsecurity OR c.relforcerowsecurity OR c.relispartition
               OR c.relkind <> 'r'
               OR EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid = c.oid AND NOT t.tgisinternal)
               OR EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conrelid = c.oid
                          AND (NOT k.convalidated OR k.condeferrable OR k.condeferred
                               OR k.contype NOT IN ('p', 'u', 'f', 'c', 'n')))
               OR EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid
                          AND (NOT i.indisvalid OR NOT i.indisready))
               OR EXISTS (SELECT 1 FROM pg_rewrite r WHERE r.ev_class = c.oid))
        )
    """))
    if unexpected:
        raise MigrationSafetyError("Unexpected managed-table database behavior.")
    actual = sa.MetaData()
    actual.reflect(bind=connection, schema="public", only=sorted(TABLES & tables))
    observed = {name: table_signature(actual.tables[f"public.{name}"])
                for name in TABLES & tables}
    expected = {table.name: table_signature(table)
                for table in registered_metadata().sorted_tables}
    differences = compare_shapes(expected, observed)
    if differences:
        raise MigrationSafetyError("Schema incompatible: " + "; ".join(differences))
    return {"baseline": BASELINE, "schema_compatible": True,
            "legacy_audio": "acknowledged unmanaged table" if legacy else "absent",
            "data_validated": False, "stamped": False}


def preflight(environment, *, allow_legacy_audio=False):
    verify_revision()  # Fail before engine creation if revision identity is wrong.
    url = target_url(environment)
    engine = engine_for(url)
    try:
        with engine.connect() as connection:
            with connection.begin():
                # Must precede every catalog query; no write path exists here.
                connection.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                verify_connection(connection)
                return inspect_schema(connection, allow_legacy_audio=allow_legacy_audio)
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-legacy-audio", action="store_true")
    arguments = parser.parse_args()
    try:
        result = preflight(os.environ, allow_legacy_audio=arguments.allow_legacy_audio)
    except MigrationSafetyError as error:
        print(str(error))
        return 1
    except Exception:
        print("Preflight failed; database and connection details suppressed.")
        return 1
    print(f"Compatible with {result['baseline']}; legacy audio: {result['legacy_audio']}.")
    print("Schema only; data not validated; no stamp performed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
