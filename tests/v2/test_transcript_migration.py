"""Frozen child DDL and guard tests. SQL emission only, never online migration."""
import io
import re
from unittest.mock import MagicMock, Mock, patch

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.runtime.environment import EnvironmentContext
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy.dialects import postgresql

from app.database.models.v2.transcript import TranscriptSegmentRow
from tests.migrations.test_connection_contract import environment
from migrations import workflow
from migrations.preflight import verify_revision

CHILD = "002b2_transcript_segments"


def revision():
    return ScriptDirectory.from_config(Config("alembic.ini")).get_revision(CHILD).module


def test_exact_revision_chain_and_frozen_child_ddl():
    verify_revision()
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    assert script.get_heads() == ["0030_review_icd_items"]
    assert [(r.revision, r.down_revision) for r in script.walk_revisions()] == [
        ("0030_review_icd_items", "002b5_attempt_execution"),
        ("002b5_attempt_execution", "002b4_processing_intent"), ("002b4_processing_intent", CHILD),
        (CHILD, "002b1_shared_foundation"), ("002b1_shared_foundation", "002b0_v1_baseline"),
        ("002b0_v1_baseline", None)]
    table = TranscriptSegmentRow.__table__
    dialect = postgresql.dialect()
    expected = [str(sa.schema.CreateTable(table).compile(dialect=dialect)),
                *(str(sa.schema.CreateIndex(i).compile(dialect=dialect)) for i in table.indexes)]
    normalize = lambda sql: "\n".join(line.rstrip() for line in sql.strip().splitlines())
    assert {normalize(sql) for sql in revision().DDL} == {normalize(sql) for sql in expected}


def test_child_sql_emission_is_additive_and_seals_children(monkeypatch):
    for key, value in environment().items():
        monkeypatch.setenv(key, value)
    output = io.StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), "002b1_shared_foundation:" + CHILD, sql=True)
    sql = output.getvalue()
    assert sql.count("CREATE TABLE") == 1
    assert "CREATE TABLE public.transcript_segments" in sql
    assert "DEFERRABLE INITIALLY DEFERRED" in sql
    assert "FOR UPDATE" in sql and "BEFORE TRUNCATE" in sql
    assert "CASCADE" not in sql and "CREATE TYPE" not in sql
    assert "ALTER TABLE public.audio_files" not in sql
    assert "CREATE OR REPLACE" not in sql


@pytest.mark.parametrize("populated", [True, False])
def test_downgrade_proves_empty_before_any_drop(populated):
    module = revision()
    bind = Mock()
    bind.scalar.return_value = populated
    with patch.object(module.context, "is_offline_mode", return_value=False), \
            patch.object(module.op, "get_bind", return_value=bind), patch.object(module.op, "execute") as execute, \
            patch.object(module.op, "drop_table") as drop:
        if populated:
            with pytest.raises(RuntimeError, match="Populated"):
                module.downgrade()
            execute.assert_not_called()
            drop.assert_not_called()
        else:
            module.downgrade()
            drop.assert_called_once_with("transcript_segments", schema="public")
        assert "ACCESS EXCLUSIVE" in str(bind.execute.call_args_list[0].args[0])
        assert "transcript_storage" in str(bind.scalar.call_args.args[0])


def test_offline_downgrade_refused_without_accessing_bind():
    module = revision()
    with patch.object(module.context, "is_offline_mode", return_value=True), \
            patch.object(module.op, "get_bind") as bind:
        with pytest.raises(RuntimeError, match="online"):
            module.downgrade()
        bind.assert_not_called()


def test_sql_warning_whitespace_matches_python_strip_without_locale_dependency():
    functions = revision().FUNCTIONS
    values = re.findall(r"U&'([^']+)'", "\n".join(functions))
    assert len(values) == 2 and values[0] == values[1]
    codepoints = {int(number, 16) for number in re.findall(r"\\([0-9A-F]{4})", values[0])}
    assert codepoints == {number for number in range(0x110000) if chr(number).isspace()}


@pytest.mark.parametrize("operation,target,accepted", [
    ("upgrade", CHILD, True), ("downgrade", "002b1_shared_foundation", True),
    ("upgrade", "head", False), ("upgrade", "heads", False), ("stamp", CHILD, False),
])
def test_online_target_gate_with_inert_connection_only(operation, target, accepted):
    # No engine.connect: mirror the accepted stamp guard tests with inert DBAPI.
    engine = sa.create_engine(environment()["ACS_MIGRATION_TEST_DATABASE_URL"])
    connection = sa.engine.Connection(engine, connection=MagicMock())
    config = workflow.configuration(connection, environment())
    try:
        with patch("migrations.safety.verify_connection"), patch.object(
                MigrationContext, "get_current_heads", return_value=(CHILD,)), patch.object(
                EnvironmentContext, "run_migrations", autospec=True) as run:
            if accepted:
                getattr(command, operation)(config, target)
                run.assert_called_once()
            else:
                with pytest.raises(CommandError, match="suppressed"):
                    getattr(command, operation)(config, target)
                run.assert_not_called()
    finally:
        connection.close()
        engine.dispose()


def test_guarded_workflow_adds_only_exact_child_destinations():
    for operation, target in (("upgrade", CHILD), ("downgrade", "002b1_shared_foundation")):
        connection = MagicMock()
        with patch.object(workflow, "verify_connection"), patch.object(workflow.command, operation) as action:
            workflow.run_migration(connection, environment(), operation, target=target)
            assert action.call_args.args[1] == target


def test_child_default_schema_comparison_preserves_names_and_typed_fk():
    from app.database.models.v2.shared import V2Base
    from tests.schema_comparison import default_schema_metadata
    from tests.v2.test_schema_comparison import differences, index_differences, index_rows, reflected_rows
    original = TranscriptSegmentRow.__table__
    names = {i.name for i in original.indexes}
    copied = default_schema_metadata(V2Base.metadata).tables[original.name]
    assert copied.schema is None
    assert not differences(copied, reflected_rows(original))
    assert not index_differences(copied, index_rows(original))
    assert original.schema == "public" and {i.name for i in original.indexes} == names
    assert all(index.table is copied for index in copied.indexes)
