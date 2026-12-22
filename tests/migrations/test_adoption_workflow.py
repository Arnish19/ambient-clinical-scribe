from unittest.mock import MagicMock, patch

import pytest
from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
import sqlalchemy as sa

from migrations import workflow
from migrations.preflight import BASELINE, EXECUTION, PROCESSING, REVIEW
from migrations.safety import MigrationSafetyError, TEST_DATABASE
from migrations.safety import _WORKFLOW_PERMIT
from tests.migrations.test_connection_contract import environment


def arguments():
    return dict(target=TEST_DATABASE, confirmation=f"ADOPT {TEST_DATABASE} {BASELINE}")


@pytest.mark.parametrize("key,value", [("target", "clinical_scribe"),
    ("confirmation", "yes"), ("revision", "head"), ("revision", "heads"),
    ("revision", "base"), ("revision", "other")])
def test_exact_confirmation_and_revision_required_before_sql(key, value):
    connection = MagicMock()
    kwargs = {**arguments(), key: value}
    with pytest.raises(MigrationSafetyError):
        workflow.adopt_on_connection(connection, environment(), **kwargs)
    connection.execute.assert_not_called()


def test_incompatible_schema_never_stamps():
    with patch.object(workflow, "verify_revision"), patch.object(workflow, "verify_connection"), patch.object(
        workflow, "inspect_schema", side_effect=MigrationSafetyError("drift")
    ), patch.object(workflow.command, "stamp") as stamp, pytest.raises(MigrationSafetyError):
        workflow.adopt_on_connection(MagicMock(), environment(), **arguments())
    stamp.assert_not_called()


def test_compatible_schema_stamps_only_exact_baseline_after_check():
    connection = MagicMock()
    events = []
    with patch.object(workflow, "verify_revision"), patch.object(workflow, "verify_connection"), patch.object(
        workflow, "inspect_schema", side_effect=lambda *a, **k: events.append("check") or {"stamped": False}
    ), patch.object(workflow.command, "stamp", side_effect=lambda *a: events.append("stamp")) as stamp:
        assert workflow.adopt_on_connection(connection, environment(), **arguments())["stamped"]
    assert events == ["check", "stamp"]
    assert stamp.call_args.args[1] == BASELINE
    assert "LOCK TABLE" in str(connection.execute.call_args.args[0])


def test_graph_refusal_precedes_stamp_and_sql():
    connection = MagicMock()
    with patch.object(workflow, "verify_revision", side_effect=MigrationSafetyError("heads")), patch.object(
        workflow.command, "stamp"
    ) as stamp, pytest.raises(MigrationSafetyError):
        workflow.adopt_on_connection(connection, environment(), **arguments())
    connection.execute.assert_not_called()
    stamp.assert_not_called()


@pytest.mark.parametrize("operation", ["stamp", "upgrade", "downgrade"])
def test_raw_online_alembic_refused_without_opening_connection(monkeypatch, operation):
    for key, value in environment().items():
        monkeypatch.setenv(key, value)
    with patch("sqlalchemy.create_engine") as engine, pytest.raises(CommandError, match="suppressed"):
        getattr(command, operation)(Config("alembic.ini"), BASELINE)
    engine.assert_not_called()


def test_stamp_with_connection_but_without_compatibility_permit_refused():
    config = workflow.configuration(MagicMock(), environment())
    with pytest.raises(CommandError, match="suppressed"):
        command.stamp(config, BASELINE)


def test_offline_stamp_head_is_also_refused(monkeypatch):
    for key, value in environment().items():
        monkeypatch.setenv(key, value)
    with pytest.raises(CommandError, match="suppressed"):
        command.stamp(Config("alembic.ini"), "head", sql=True)


def test_wrong_cli_confirmation_never_constructs_engine(capsys):
    with patch("sys.argv", ["adoption", "--target", TEST_DATABASE, "--confirm", "yes",
                             "--revision", BASELINE]), patch.dict(workflow.os.environ, environment()), patch.object(
        workflow, "engine_for"
    ) as engine:
        assert workflow.main() == 1
    engine.assert_not_called()
    assert "suppressed" in capsys.readouterr().out


@pytest.mark.parametrize("revision,permit,purge,accepted", [
    (BASELINE, False, False, False), ("head", True, False, False),
    ("heads", True, False, False), (BASELINE, True, True, False),
    (BASELINE, True, False, True),
])
def test_env_checks_original_stamp_options_without_any_database_io(revision, permit, purge, accepted):
    # A real SQLAlchemy connection object over an inert DBAPI placeholder gives
    # Alembic its real dialect/options without engine.connect or network access.
    engine = sa.create_engine(environment()["ACS_MIGRATION_TEST_DATABASE_URL"])
    connection = sa.engine.Connection(engine, connection=MagicMock())
    config = workflow.configuration(connection, environment())
    if permit:
        config.attributes["adoption_permit"] = _WORKFLOW_PERMIT
    try:
        with patch("migrations.safety.verify_connection"), patch.object(
            EnvironmentContext, "run_migrations", autospec=True
        ) as run:
            if accepted:
                command.stamp(config, revision, purge=purge)
                run.assert_called_once()
            else:
                with pytest.raises(CommandError, match="suppressed"):
                    command.stamp(config, revision, purge=purge)
                run.assert_not_called()
    finally:
        connection.close()
        engine.dispose()


@pytest.mark.parametrize("operation,target,heads,accepted", [
    ("upgrade", REVIEW, (EXECUTION,), True),
    ("upgrade", REVIEW, (PROCESSING,), False),
    ("upgrade", "head", (EXECUTION,), False),
    ("downgrade", EXECUTION, (REVIEW,), True),
    ("downgrade", EXECUTION, (EXECUTION,), False),
    ("downgrade", PROCESSING, (REVIEW,), False),
    ("downgrade", "base", (REVIEW,), False),
    ("downgrade", PROCESSING, (EXECUTION,), True),
])
def test_guarded_review_transitions_without_database_io(operation, target, heads, accepted):
    engine = sa.create_engine(environment()["ACS_MIGRATION_TEST_DATABASE_URL"])
    connection = sa.engine.Connection(engine, connection=MagicMock())
    try:
        with patch("migrations.safety.verify_connection"), patch.object(
            workflow, "verify_connection"
        ), patch.object(MigrationContext, "get_current_heads", return_value=heads), patch.object(
            EnvironmentContext, "run_migrations", autospec=True
        ) as run:
            if accepted:
                workflow.run_migration(connection, environment(), operation, target=target)
                run.assert_called_once()
            else:
                with pytest.raises((MigrationSafetyError, CommandError)):
                    workflow.run_migration(connection, environment(), operation, target=target)
                run.assert_not_called()
    finally:
        connection.close()
        engine.dispose()
