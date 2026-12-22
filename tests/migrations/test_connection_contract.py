from unittest.mock import MagicMock, patch

import pytest

from migrations.safety import MigrationSafetyError, engine_for, target_url, verify_connection


def environment():
    return {"ACS_MIGRATION_TEST_DATABASE_URL":
            "postgresql+psycopg2://acs_test_v1_migration_runner@127.0.0.1/acs_test_v2_migration_disposable",
            "ACS_MIGRATION_TEST_CONFIRM_DATABASE": "acs_test_v2_migration_disposable"}


def test_designated_database_only():
    assert target_url(environment()).database == "acs_test_v2_migration_disposable"


@pytest.mark.parametrize("name", ["clinical_scribe", "ambient_clinical_scribe", "postgres",
                                  "template0", "template1", "acs_test_clinical_scribe_v2_integration",
                                  "acs_test_v1_smoke", "acs_test_other",
                                  "acs_test_v1_demo_20261123",
                                  "acs_test_v1_migration_20261114"])
def test_rejects_all_other_databases(name):
    env = environment()
    env["ACS_MIGRATION_TEST_DATABASE_URL"] = (
        f"postgresql+psycopg2://acs_test_v1_migration_runner@127.0.0.1/{name}")
    env["ACS_MIGRATION_TEST_CONFIRM_DATABASE"] = name
    with pytest.raises(MigrationSafetyError):
        target_url(env)


def test_no_legacy_or_application_fallback():
    for key in ("DATABASE_URL", "ACS_TEST_DATABASE_URL", "ACS_MIGRATION_DATABASE_URL"):
        with pytest.raises(MigrationSafetyError):
            target_url({key: environment()["ACS_MIGRATION_TEST_DATABASE_URL"]})


@pytest.mark.parametrize("field,value", [("database", "clinical_scribe"),
    ("login", "postgres"), ("role", "postgres"), ("unsafe", True),
    ("search_path", '"$user", public'), ("foreign_owner", True), ("memberships", True)])
def test_connection_identity_and_privilege_refusals(field, value):
    row = dict(database="acs_test_v2_migration_disposable", login="acs_test_v1_migration_runner",
               role="acs_test_v1_migration_runner", unsafe=False, search_path="public",
               foreign_owner=False, memberships=False)
    row[field] = value
    connection = MagicMock()
    connection.execute.return_value.mappings.return_value.one.return_value = row
    with pytest.raises(MigrationSafetyError):
        verify_connection(connection)


def test_accepts_verified_restricted_connection():
    connection = MagicMock()
    connection.execute.return_value.mappings.return_value.one.return_value = dict(
        database="acs_test_v2_migration_disposable", login="acs_test_v1_migration_runner",
        role="acs_test_v1_migration_runner", unsafe=False, search_path="public",
        foreign_owner=False, memberships=False)
    verify_connection(connection)


def test_autocommit_refused_before_catalog_reads():
    connection = MagicMock()
    connection.connection.dbapi_connection.autocommit = True
    with pytest.raises(MigrationSafetyError, match="Autocommit"):
        verify_connection(connection)
    connection.execute.assert_not_called()


def test_online_engine_cannot_fall_back_to_libpq_password(monkeypatch):
    monkeypatch.setenv("PGPASSWORD", "unused-sentinel")
    with patch("sqlalchemy.create_engine") as engine, pytest.raises(MigrationSafetyError, match="explicit test URL password"):
        engine_for(target_url(environment()))
    engine.assert_not_called()
