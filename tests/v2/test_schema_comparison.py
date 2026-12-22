"""Exercise Alembic's real comparators with offline PostgreSQL reflection rows."""
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic.autogenerate.api import AutogenContext
from alembic.autogenerate.compare.constraints import _compare_foreign_keys
from alembic.autogenerate.compare.constraints import _compare_indexes_and_uniques
from alembic.operations.ops import ModifyTableOps
from alembic.runtime.migration import MigrationContext
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.database.models.v2.shared import SHARED_TABLES, V2Base
from tests.schema_comparison import default_schema_metadata
from migrations.preflight import SHARED


def reflected_rows(table):
    return [dict(
        name=fk.name or table.name + "_" + "_".join(fk.column_keys) + "_fkey",
        constrained_columns=list(fk.column_keys),
        referred_schema=None, referred_table=fk.elements[0].column.table.name,
        referred_columns=[element.column.name for element in fk.elements],
        options={"ondelete": "RESTRICT"},
    ) for fk in table.foreign_key_constraints]


def differences(table, rows):
    context = AutogenContext(MigrationContext.configure(dialect_name="postgresql"))
    context.inspector = SimpleNamespace(info_cache={}, get_foreign_keys=Mock(return_value=rows))
    reflected = sa.Table(table.name, sa.MetaData(),
                         *(sa.Column(c.name, c.type) for c in table.columns))
    operations = ModifyTableOps(table.name, [])
    _compare_foreign_keys(context, operations, None, table.name, reflected, table)
    return operations.ops


@pytest.mark.parametrize("name", SHARED_TABLES)
def test_default_schema_foreign_keys_match_without_mutating_orm(name):
    original = V2Base.metadata.tables["public." + name]
    rows = reflected_rows(original)
    if rows:
        assert differences(original, rows)  # Reproduce explicit-public vs None failure.
    comparison = default_schema_metadata(V2Base.metadata).tables[name]
    assert not differences(comparison, rows)
    assert original.schema == "public"
    assert all(e.column.table.schema == "public"
               for fk in original.foreign_key_constraints for e in fk.elements)


@pytest.mark.parametrize("change", ["delete", "update", "deferred", "target", "composite", "missing", "schema"])
def test_normalization_still_detects_real_lineage_drift(change):
    table = default_schema_metadata(V2Base.metadata).tables["artifact_revisions"]
    rows = reflected_rows(table)
    parent = next(row for row in rows if row["name"] == "fk_revision_parent")
    if change == "delete":
        parent["options"]["ondelete"] = "CASCADE"
    elif change == "update":
        parent["options"]["onupdate"] = "CASCADE"
    elif change == "deferred":
        parent["options"].update(deferrable=True, initially="DEFERRED")
    elif change == "target":
        parent["referred_columns"][-1] = "transcript_kind"
    elif change == "composite":
        parent["constrained_columns"] = ["parent_revision_id"]
        parent["referred_columns"] = ["id"]
    elif change == "missing":
        rows.remove(parent)
    else:
        parent["referred_schema"] = "other"
    assert differences(table, rows)


def index_differences(table, rows):
    context = AutogenContext(MigrationContext.configure(dialect_name="postgresql"))
    context.inspector = SimpleNamespace(
        info_cache={}, get_indexes=Mock(return_value=rows),
        get_unique_constraints=Mock(return_value=[
            dict(name=c.name, column_names=list(c.columns.keys()))
            for c in table.constraints if isinstance(c, sa.UniqueConstraint)
        ]),
    )
    reflected = sa.Table(table.name, sa.MetaData(),
                         *(sa.Column(c.name, c.type) for c in table.columns))
    operations = ModifyTableOps(table.name, [])
    _compare_indexes_and_uniques(context, operations, None, table.name, reflected, table)
    return operations.ops


def index_rows(table):
    return [dict(name=index.name, column_names=list(index.columns.keys()),
                 unique=index.unique) for index in table.indexes]


@pytest.mark.parametrize("name", SHARED_TABLES)
def test_default_schema_indexes_match_without_mutating_orm(name):
    original = V2Base.metadata.tables["public." + name]
    before = [(i, i.name, i.table, tuple(i.expressions), dict(i.dialect_kwargs))
              for i in original.indexes]
    comparison = default_schema_metadata(V2Base.metadata).tables[name]
    assert not index_differences(comparison, index_rows(original))
    assert comparison.schema is None
    assert all(i.table is comparison for i in comparison.indexes)
    dialect = postgresql.dialect()
    assert {str(sa.schema.CreateIndex(i).compile(dialect=dialect))
            for i in comparison.indexes} == {
        str(sa.schema.CreateIndex(i).compile(dialect=dialect)).replace(" ON public.", " ON ")
        for i in original.indexes
    }
    for index, index_name, owner, expressions, options in before:
        assert index.name == index_name and index.table is owner
        assert tuple(index.expressions) == expressions
        assert dict(index.dialect_kwargs) == options
    assert original.schema == "public"


@pytest.mark.parametrize("change", ["missing", "extra", "unique", "columns", "order"])
def test_index_drift_remains_detectable(change):
    original = V2Base.metadata.tables["public.audit_events"]
    table = default_schema_metadata(V2Base.metadata).tables["audit_events"]
    rows = index_rows(original)
    index = next(row for row in rows if row["name"] == "ix_audit_order")
    if change == "missing":
        rows.remove(index)
    elif change == "extra":
        rows.append(dict(name="unexpected_index", column_names=["id"], unique=False))
    elif change == "unique":
        index["unique"] = True
    elif change == "columns":
        index["column_names"] = ["id"]
    else:
        index["column_names"] = list(reversed(index["column_names"]))
    assert index_differences(table, rows)


def test_raw_default_schema_copy_reproduces_reported_remove_index():
    original = V2Base.metadata.tables["public.artifact_revisions"]
    raw = original.to_metadata(sa.MetaData(), schema=None)
    diffs = [op.to_diff_tuple() for op in index_differences(raw, index_rows(original))]
    assert any(kind == "remove_index" and
               index.name == "ix_public_artifact_revisions_consultation_id"
               for kind, index in diffs)
    assert any(kind == "add_index" and
               index.name == "ix_artifact_revisions_consultation_id"
               for kind, index in diffs)
    normalized = default_schema_metadata(V2Base.metadata).tables[original.name]
    assert not index_differences(normalized, index_rows(original))


@pytest.mark.parametrize("name", SHARED_TABLES)
def test_indexes_match_independent_frozen_migration_ddl(name):
    from tests.revision_metadata import before_processing
    historical = before_processing(V2Base.metadata)
    module = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(SHARED).module
    rows = []
    for statement in module.DDL:
        if not statement.startswith("CREATE INDEX"):
            continue
        # Deliberately accept only the plain indexes approved in this revision.
        # A new predicate, expression, uniqueness or option requires review.
        match = re.fullmatch(r"CREATE INDEX (\w+) ON public\.(\w+) \(([\w, ]+)\)", statement)
        assert match is not None, statement
        index_name, table_name, columns = match.groups()
        if table_name == name:
            rows.append(dict(name=index_name, column_names=columns.split(", "), unique=False))
    original = historical.tables["public." + name]
    assert sorted(rows, key=lambda row: row["name"]) == sorted(
        index_rows(original), key=lambda row: row["name"])
    normalized = default_schema_metadata(historical).tables[name]
    assert not index_differences(normalized, rows)


def test_normalization_preserves_other_schema_and_explicit_index_options():
    metadata = sa.MetaData()
    table = sa.Table("example", metadata, sa.Column("id", sa.Integer),
                     sa.Column("value", sa.Integer), schema="other")
    index = sa.Index("explicit_index", table.c.value, table.c.id, unique=True,
                     postgresql_where=sa.text("value > 0"), postgresql_using="btree",
                     postgresql_include=["value"], postgresql_with={"fillfactor": 80})
    copied = default_schema_metadata(metadata).tables["other.example"]
    copied_index, = copied.indexes
    assert copied.schema == "other" and copied_index.table is copied
    assert copied_index is not index
    assert str(sa.schema.CreateIndex(copied_index).compile(dialect=postgresql.dialect())) == str(
        sa.schema.CreateIndex(index).compile(dialect=postgresql.dialect()))
    assert index.table is table and table.schema == "other"
