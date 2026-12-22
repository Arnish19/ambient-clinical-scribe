import io
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql

from app.database.models.v2.shared import SHARED_TABLES, V2Base
from migrations.preflight import BASELINE, SHARED, verify_revision
from tests.migrations.test_connection_contract import environment


def revision():
    return ScriptDirectory.from_config(Config("alembic.ini")).get_revision(SHARED).module


def test_exact_revision_chain_and_frozen_shared_table_index_definitions():
    verify_revision()
    module = revision()
    assert module.down_revision == BASELINE
    expected = set()
    dialect = postgresql.dialect()
    for name in SHARED_TABLES:
        table = V2Base.metadata.tables["public." + name]
        expected.add(str(sa.schema.CreateTable(table).compile(dialect=dialect)).strip())
        # The exact fourth-revision index is separately frozen/compared there.
        expected.update(str(sa.schema.CreateIndex(i).compile(dialect=dialect)) for i in table.indexes
                        if i.name != "uq_processing_cleanup")
        expected.update(str(sa.schema.AddConstraint(fk).compile(dialect=dialect))
                        for fk in table.foreign_key_constraints if fk.use_alter)
    normalized = lambda sql: "\n".join(line.rstrip() for line in sql.strip().splitlines())
    assert {normalized(sql) for sql in module.DDL} == {normalized(sql) for sql in expected}


def test_shared_upgrade_sql_is_additive_and_contains_immutability(monkeypatch):
    for key, value in environment().items():
        monkeypatch.setenv(key, value)
    output = io.StringIO()
    command.upgrade(Config("alembic.ini", output_buffer=output), SHARED, sql=True)
    sql = output.getvalue()
    assert sql.count("CREATE TABLE public.audio_files") == 1
    for name in SHARED_TABLES:
        assert f"CREATE TABLE public.{name}" in sql
    assert "CREATE TRIGGER immutable_history" in sql
    assert "BEFORE TRUNCATE" in sql
    assert "IF NOT EXISTS" not in sql and "CASCADE" not in sql
    assert "ALTER TABLE public.audio_files" not in sql
    assert "CREATE TABLE public.transcript_segments" not in sql
    assert "CREATE TYPE public.audiostatus" in sql
    assert sql.count("CREATE TYPE") == 1


def test_shared_downgrade_refuses_offline_and_populated_before_any_drop():
    module = revision()
    with patch.object(module.context, "is_offline_mode", return_value=True), pytest.raises(RuntimeError, match="online"):
        module.downgrade()
    with patch.object(module.context, "is_offline_mode", return_value=False), patch.object(module.op, "get_bind") as bind, patch.object(module.op, "drop_table") as drop:
        bind.return_value.scalar.return_value = True
        with pytest.raises(RuntimeError, match="Populated"):
            module.downgrade()
        drop.assert_not_called()
        assert "ACCESS EXCLUSIVE" in str(bind.return_value.execute.call_args.args[0])


def test_empty_shared_downgrade_drops_only_shared_objects():
    module = revision()
    with patch.object(module.context, "is_offline_mode", return_value=False), patch.object(module.op, "get_bind") as bind, patch.object(module.op, "drop_table") as drop, patch.object(module.op, "drop_constraint"), patch.object(module.op, "execute"):
        bind.return_value.scalar.return_value = False
        module.downgrade()
    assert [call.args[0] for call in drop.call_args_list] == list(reversed(SHARED_TABLES))
