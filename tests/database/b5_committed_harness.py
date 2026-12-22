"""B5-only committed fixture policy and restricted catalog cleanup."""
from contextlib import contextmanager

import sqlalchemy as sa

from migrations.preflight import EXECUTION
from migrations.safety import MigrationSafetyError, TEST_DATABASE
from tests.database.test_migrations import catalog
from tests.database.test_processing_intent import definitions

APPROVAL = "ACS_MIGRATION_TEST_COMMITTED_EXECUTION_SCENARIOS"
TEST_MODULE = "tests/database/test_attempt_execution_committed.py"
OLDER_APPROVALS = (
    "ACS_MIGRATION_TEST_COMMITTED_SCENARIOS",
    "ACS_MIGRATION_TEST_COMMITTED_PROCESSING_SCENARIOS",
)
TABLES = (
    "alembic_version", "audio_files", "transcripts", "soap_notes",
    "review_principals", "audio_access_grants", "consultations",
    "consultation_grants", "artifact_revisions", "audit_events",
    "mutation_receipts", "transcript_segments", "transcription_sources",
    "processing_runs", "processing_attempts", "processing_attempt_executions",
)
FUNCTIONS = (
    "acs_shared_immutable", "acs_principal_identity", "acs_revision_insert",
    "acs_consultation_update", "acs_transcript_profile", "acs_transcript_child",
    "acs_transcript_complete", "acs_processing_source",
    "acs_processing_revision_source", "acs_processing_run_guard",
    "acs_processing_attempt_guard", "acs_processing_consistent",
    "acs_processing_cleanup", "acs_execution_guard_v5",
    "acs_processing_run_guard_v5", "acs_processing_attempt_guard_v5",
    "acs_processing_consistent_v5",
)
ENUM = "public.audiostatus"
TABLE_LIST = ", ".join(f"public.{name}" for name in TABLES)
FUNCTION_LIST = ", ".join(f"public.{name}()" for name in FUNCTIONS)


def approved(run_database, environment):
    return (run_database and environment.get(APPROVAL) == TEST_DATABASE
            and not any(environment.get(name) for name in OLDER_APPROVALS))


def snapshot(connection):
    identities = tuple(connection.execute(sa.text("""
        SELECT 'relation', c.oid FROM pg_class c
          WHERE c.relnamespace = 'public'::regnamespace
        UNION ALL
        SELECT 'type', t.oid FROM pg_type t WHERE t.typnamespace = 'public'::regnamespace
        UNION ALL
        SELECT 'function', p.oid FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
        UNION ALL
        SELECT 'trigger', t.oid FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
          WHERE c.relnamespace = 'public'::regnamespace AND NOT t.tgisinternal
        UNION ALL
        SELECT 'namespace object:' || d.classid::regclass::text, d.objid FROM pg_depend d
          WHERE d.refclassid='pg_namespace'::regclass AND d.refobjid='public'::regnamespace
        UNION ALL
        SELECT 'extension', e.oid FROM pg_extension e WHERE e.extname <> 'plpgsql'
        ORDER BY 1,2
    """)).tuples())
    return catalog(connection), definitions(connection), identities


def require_empty(state, role):
    if state != ((("schema", "public", "", role),), (), ()):
        raise MigrationSafetyError("B5 committed cases require an empty catalog.")


def require_inventory(state, role):
    entries, _, _ = state
    expected = {("schema", "public", "", role), ("type", "public", "audiostatus", "e")}
    expected.update(("relation", "public", name, "r") for name in TABLES)
    expected.update(("function", "public", name, "") for name in FUNCTIONS)
    # Indexes and implicit table/array types are dependent objects. Their exact
    # definitions and names are retained in the snapshot for the drift check.
    actual = {row for row in entries
              if not (row[0] == "relation" and row[3] == "i"
                      or row[0] == "type" and row[3] in {"b", "c"}) and row[0] in {
                  "schema", "relation", "type", "function",
              }}
    if actual != expected:
        raise MigrationSafetyError("B5 committed catalog inventory differs from the reviewed inventory.")


def cleanup(connection, owned, role):
    if snapshot(connection) != owned:
        raise MigrationSafetyError("B5 catalog drift detected. Cleanup refused.")
    connection.execute(sa.text(f"LOCK TABLE {TABLE_LIST} IN ACCESS EXCLUSIVE MODE"))
    if (snapshot(connection) != owned
            or connection.scalar(sa.text("SELECT version_num FROM public.alembic_version")) != EXECUTION):
        raise MigrationSafetyError("B5 catalog or revision drift detected. Cleanup refused.")
    # Drop exactly the mutually dependent tables together using RESTRICT.
    # User triggers, constraints, indexes and row types belong to those tables.
    connection.execute(sa.text(f"DROP TABLE {TABLE_LIST} RESTRICT"))
    connection.execute(sa.text(f"DROP FUNCTION {FUNCTION_LIST} RESTRICT"))
    connection.execute(sa.text(f"DROP TYPE {ENUM} RESTRICT"))
    require_empty(snapshot(connection), role)


@contextmanager
def fresh_transaction(engine):
    """Close the physical session on exit, including for replay/readback checks."""
    with engine.connect() as connection:
        connection.detach()
        with connection.begin():
            yield connection
