from unittest.mock import Mock

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.database.models.v2.review import ICDRevisionItem
from migrations.preflight import EXECUTION, REVIEW, verify_revision


def test_review_migration_is_additive_and_seals_published_decisions(monkeypatch):
    verify_revision()
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    migration = scripts.get_revision(REVIEW).module
    assert migration.down_revision == EXECUTION
    operations = Mock()
    monkeypatch.setattr(migration, "op", operations)
    migration.upgrade()
    statements = [call.args[0] for call in operations.execute.call_args_list]
    assert statements[0] == migration.TABLE
    orm_ddl = str(CreateTable(ICDRevisionItem.__table__).compile(dialect=postgresql.dialect()))
    for constraint in ICDRevisionItem.__table__.constraints:
        if constraint.name:
            assert constraint.name in migration.TABLE and constraint.name in orm_ddl
    assert "item_sequence <= coalesce(head_sequence, 0)" in migration.INSERT_GUARD
    assert "FOR UPDATE" in migration.INSERT_GUARD
    assert any("BEFORE UPDATE OR DELETE" in sql for sql in statements)
    assert any("BEFORE TRUNCATE" in sql for sql in statements)
    operations.reset_mock()
    migration.downgrade()
    assert "Cannot downgrade populated" in operations.execute.call_args_list[1].args[0]
