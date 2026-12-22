"""Execute the catalog predicate over synthetic rows, without PostgreSQL IO.

SQLite is only an evaluator for this portable SELECT/EXISTS predicate. It is
not evidence of PostgreSQL reflection, constraint enforcement or migration DDL.
"""
from contextlib import contextmanager
from unittest.mock import patch

import pytest
import sqlalchemy as sa

from migrations import preflight
from migrations.safety import MigrationSafetyError
from tests.migrations.test_preflight import inspector_fixture


@contextmanager
def synthetic_catalog(*, constraint_type="n", validated=True, deferrable=False,
                      deferred=False, nullable_drift=False):
    engine = sa.create_engine("sqlite://")
    inspector = inspector_fixture()
    inspector.get_table_names.return_value.append("audio")

    def reflect(metadata, **kwargs):
        for table in preflight.registered_metadata().sorted_tables:
            table.to_metadata(metadata, schema="public", referred_schema_fn=lambda *args: "public")
        if nullable_drift:
            metadata.tables["public.transcripts"].c.language.nullable = True

    try:
        with engine.begin() as connection:
            for ddl in (
                "CREATE TABLE pg_namespace (oid integer, nspname text)",
                "CREATE TABLE pg_class (oid integer, relnamespace integer, relname text, "
                "relrowsecurity boolean, relforcerowsecurity boolean, relispartition boolean, relkind text)",
                "CREATE TABLE pg_constraint (conrelid integer, convalidated boolean, "
                "condeferrable boolean, condeferred boolean, contype text)",
                "CREATE TABLE pg_trigger (tgrelid integer, tgisinternal boolean)",
                "CREATE TABLE pg_index (indrelid integer, indisvalid boolean, indisready boolean)",
                "CREATE TABLE pg_rewrite (ev_class integer)",
            ):
                connection.execute(sa.text(ddl))
            connection.execute(sa.text("INSERT INTO pg_namespace VALUES (1, 'public')"))
            for oid, table in enumerate(preflight.registered_metadata().sorted_tables, start=1):
                connection.execute(sa.text("INSERT INTO pg_class VALUES (:oid, 1, :name, 0, 0, 0, 'r')"),
                                   {"oid": oid, "name": table.name})
                # PostgreSQL 18 adds one catalog entry for each NOT NULL column.
                for column in table.columns:
                    if not column.nullable:
                        connection.execute(sa.text("INSERT INTO pg_constraint VALUES (:oid, :valid, :deferrable, :deferred, :kind)"),
                                           {"oid": oid, "valid": validated, "deferrable": deferrable,
                                            "deferred": deferred, "kind": constraint_type})
            with patch.object(sa, "inspect", return_value=inspector), patch.object(sa.MetaData, "reflect", reflect):
                yield connection
    finally:
        engine.dispose()


def test_pg18_not_null_catalog_rows_accept_compatible_v1_with_legacy_audio():
    with synthetic_catalog() as connection:
        result = preflight.inspect_schema(connection, allow_legacy_audio=True)
    assert result["schema_compatible"]
    assert result["legacy_audio"] == "acknowledged unmanaged table"
    assert not result["stamped"]


@pytest.mark.parametrize("options", [
    {"validated": False}, {"deferrable": True}, {"deferred": True},
    {"constraint_type": "x"}, {"constraint_type": "t"}, {"constraint_type": "unexpected"},
])
def test_unsafe_catalog_constraints_still_refused(options):
    with synthetic_catalog(**options) as connection, pytest.raises(MigrationSafetyError, match="database behavior"):
        preflight.inspect_schema(connection, allow_legacy_audio=True)


def test_pg18_catalog_acceptance_does_not_bypass_column_nullability_check():
    with synthetic_catalog(nullable_drift=True) as connection, pytest.raises(
        MigrationSafetyError, match="transcripts: columns differs"
    ):
        preflight.inspect_schema(connection, allow_legacy_audio=True)


def test_pg18_catalog_acceptance_still_requires_explicit_legacy_acknowledgement():
    with synthetic_catalog() as connection, pytest.raises(MigrationSafetyError, match="unacknowledged"):
        preflight.inspect_schema(connection)
