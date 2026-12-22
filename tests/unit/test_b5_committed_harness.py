"""Offline verification of the B5-only launcher and cleanup guards."""
from unittest.mock import Mock

import pytest
from sqlalchemy.engine import make_url

import run_b5_committed_tests as launcher
from migrations.preflight import EXECUTION
from migrations.safety import MigrationSafetyError, TEST_DATABASE, TEST_ROLE, target_url
from tests.database import b5_committed_harness as harness

EMPTY = ((("schema", "public", "", TEST_ROLE),), (), ())
OWNED = (EMPTY[0] + (("type", "public", "audiostatus", "e"),)
         + tuple(("relation", "public", name, "r") for name in harness.TABLES)
         + tuple(("function", "public", name, "") for name in harness.FUNCTIONS), (), ())


def test_only_exact_b5_approval_enables_the_harness():
    consent = {harness.APPROVAL: TEST_DATABASE}
    assert harness.approved(True, consent)
    assert not harness.approved(False, consent)
    assert not harness.approved(True, {harness.APPROVAL: "1"})
    for name in harness.OLDER_APPROVALS:
        assert not harness.approved(True, {name: TEST_DATABASE})
        assert not harness.approved(True, consent | {name: TEST_DATABASE})


def test_launcher_replaces_environment_overrides_without_exposing_credentials(monkeypatch):
    inherited = {name: "inherited" for name in (
        *harness.OLDER_APPROVALS, "PGOPTIONS", "PGHOSTADDR", "PGSERVICEFILE",
        "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "ACS_TEST_DATABASE_URL",
        "ACS_MIGRATION_TEST_DATABASE_URL", harness.APPROVAL,
    )}
    monkeypatch.setattr(launcher.sys, "argv", ["run_b5_committed_tests.py"])
    monkeypatch.setattr(launcher.sys, "stdin", Mock(isatty=Mock(return_value=True)))
    monkeypatch.setattr(launcher.os, "environ", inherited)
    monkeypatch.setattr("builtins.input", lambda prompt: launcher.CONFIRMATION)
    monkeypatch.setattr(launcher.getpass, "getpass", lambda prompt: "synthetic@:/password")
    invoke = Mock(return_value=0)
    monkeypatch.setattr(launcher.subprocess, "call", invoke)

    assert launcher.main() == 0

    argv = invoke.call_args.args[0]
    environment = invoke.call_args.kwargs["env"]
    assert [arg for arg in argv if arg.endswith(".py")] == [str(launcher.ROOT / harness.TEST_MODULE)]
    assert "--run-database" in argv and "--run-real-models" not in argv
    assert "--tb=no" in argv and "--show-capture=no" in argv
    assert all("synthetic" not in arg for arg in argv)
    assert target_url(environment) == make_url(environment["ACS_MIGRATION_TEST_DATABASE_URL"])
    assert target_url(environment).password == "synthetic@:/password"
    assert harness.approved(True, environment)
    assert environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    assert set(inherited) & set(environment) == {"ACS_MIGRATION_TEST_DATABASE_URL", harness.APPROVAL}


def test_launcher_refuses_missing_typed_approval_before_password_or_subprocess(monkeypatch):
    monkeypatch.setattr(launcher.sys, "argv", ["run_b5_committed_tests.py"])
    monkeypatch.setattr(launcher.sys, "stdin", Mock(isatty=Mock(return_value=True)))
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    password, invoke = Mock(), Mock()
    monkeypatch.setattr(launcher.getpass, "getpass", password)
    monkeypatch.setattr(launcher.subprocess, "call", invoke)
    assert launcher.main() == 2
    password.assert_not_called()
    invoke.assert_not_called()


def test_inventory_refuses_existing_catalog_extra_objects_and_missing_owned_tables():
    harness.require_empty(EMPTY, TEST_ROLE)
    harness.require_inventory(OWNED, TEST_ROLE)
    with pytest.raises(MigrationSafetyError, match="empty"):
        harness.require_empty(OWNED, TEST_ROLE)
    with pytest.raises(MigrationSafetyError, match="inventory"):
        harness.require_inventory((OWNED[0] + (("function", "public", "foreign_function", ""),), (), ()), TEST_ROLE)
    with pytest.raises(MigrationSafetyError, match="inventory"):
        harness.require_inventory((OWNED[0][:-1], (), ()), TEST_ROLE)


@pytest.mark.parametrize("drift", ["before-lock", "after-lock", "object-id", "revision"])
def test_cleanup_refuses_to_drop_on_catalog_or_revision_drift(monkeypatch, drift):
    changed = (OWNED[0], (("function", "changed", "different"),), ())
    if drift == "object-id":
        changed = (OWNED[0], OWNED[1], (("function", 1234),))
    observed = [changed] if drift == "before-lock" else [
        OWNED, changed if drift in {"after-lock", "object-id"} else OWNED,
    ]
    monkeypatch.setattr(harness, "snapshot", Mock(side_effect=observed))
    connection = Mock()
    connection.scalar.return_value = "wrong"
    with pytest.raises(MigrationSafetyError, match="drift"):
        harness.cleanup(connection, OWNED, TEST_ROLE)
    statements = [str(call.args[0]) for call in connection.execute.call_args_list]
    assert statements == ([] if drift == "before-lock" else [
        f"LOCK TABLE {harness.TABLE_LIST} IN ACCESS EXCLUSIVE MODE",
    ])


def test_cleanup_only_drops_reviewed_inventory_and_checks_empty_before_caller_commit(monkeypatch):
    monkeypatch.setattr(harness, "snapshot", Mock(side_effect=[OWNED, OWNED, EMPTY]))
    connection = Mock()
    connection.scalar.return_value = EXECUTION
    harness.cleanup(connection, OWNED, TEST_ROLE)
    assert [str(call.args[0]) for call in connection.execute.call_args_list[1:]] == [
        f"DROP TABLE {harness.TABLE_LIST} RESTRICT",
        f"DROP FUNCTION {harness.FUNCTION_LIST} RESTRICT",
        f"DROP TYPE {harness.ENUM} RESTRICT",
    ]
    connection.commit.assert_not_called()
