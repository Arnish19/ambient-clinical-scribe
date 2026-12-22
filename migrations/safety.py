"""Fail-closed, credential-safe targeting for isolated migration verification."""
from sqlalchemy import text
from sqlalchemy.engine import make_url

PROTECTED_DATABASES = frozenset({
    "clinical_scribe",
    "ambient_clinical_scribe",
    "acs_test_v1_demo_20261123",
    "acs_test_v1_migration_20261114",
})
TEST_DATABASE = "acs_test_v2_migration_disposable"
TEST_ROLE = "acs_test_v1_migration_runner"
_WORKFLOW_PERMIT = object()


class MigrationSafetyError(ValueError):
    """Only fixed, non-sensitive messages may cross the CLI boundary."""


def target_url(environment):
    try:
        url = make_url(environment.get("ACS_MIGRATION_TEST_DATABASE_URL", ""))
    except Exception:
        raise MigrationSafetyError("An explicit migration target URL is required.") from None
    if (
        url.drivername != "postgresql+psycopg2"
        or url.database in PROTECTED_DATABASES
        or url.database != TEST_DATABASE
        or url.username != TEST_ROLE
        or environment.get("ACS_MIGRATION_TEST_CONFIRM_DATABASE") != TEST_DATABASE
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.query
        or any(environment.get(k) for k in (
            "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS", "PGHOSTADDR",
        ))
    ):
        raise MigrationSafetyError("Refusing an unconfirmed or unsafe migration target.")
    return url


def verify_connection(connection):
    """Run before any DDL/DML. Do not infer privileges from the URL username."""
    if (connection.get_execution_options().get("isolation_level") == "AUTOCOMMIT"
            or connection.connection.dbapi_connection.autocommit is True):
        raise MigrationSafetyError("Autocommit is forbidden for migration verification.")
    row = connection.execute(text("""
        SELECT current_database() AS database, session_user AS login,
          current_user AS role, current_setting('search_path') AS search_path,
          (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
           OR r.rolbypassrls) AS unsafe,
          EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid) AS memberships,
          (EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                   AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%'
                   AND c.relowner <> r.oid)
           OR EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
                      WHERE n.nspname = 'public' AND t.typowner <> r.oid)
           OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                      WHERE n.nspname = 'public' AND p.proowner <> r.oid)
           OR EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspname = 'public'
                      AND n.nspowner <> r.oid)) AS foreign_owner
        FROM pg_roles r WHERE r.rolname = current_user
    """)).mappings().one()
    if (row["database"] != TEST_DATABASE or row["login"] != TEST_ROLE
            or row["role"] != TEST_ROLE or row["unsafe"] or row["memberships"]
            or row["search_path"] != "public" or row["foreign_owner"]):
        raise MigrationSafetyError("Unsafe database identity, role, search path or ownership.")


def engine_for(url):
    from sqlalchemy import create_engine

    if url.database != TEST_DATABASE or url.database in PROTECTED_DATABASES:
        raise MigrationSafetyError("Refusing an unsafe online migration target.")
    if not url.password:
        raise MigrationSafetyError("An explicit test URL password is required for online access.")
    return create_engine(
        url, echo=False, hide_parameters=True,
        connect_args={"connect_timeout": 5, "options":
                      "-csearch_path=public -cstatement_timeout=30000 -clock_timeout=5000"},
    )
