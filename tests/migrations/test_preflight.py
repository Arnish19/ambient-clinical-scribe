from copy import deepcopy
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql

from migrations import preflight as module
from migrations.safety import MigrationSafetyError, target_url


def shapes(metadata):
    return {table.name: module.table_signature(table) for table in metadata.sorted_tables}


def test_frozen_migration_matches_registered_orm():
    revision = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(module.BASELINE).module
    metadata = sa.MetaData()

    def capture(name, *elements, **kwargs):
        sa.Table(name, metadata, *elements, **kwargs)

    with patch.object(revision.op, "create_table", capture), patch.object(
        revision.op, "get_bind"
    ), patch.object(postgresql.ENUM, "create"):
        revision.upgrade()
    assert shapes(metadata) == shapes(module.registered_metadata())


@pytest.mark.parametrize("category", ["columns", "primary_key", "foreign_keys",
                                     "unique_constraints", "indexes", "checks"])
def test_each_schema_category_drift_is_refused(category):
    expected = shapes(module.registered_metadata())
    observed = deepcopy(expected)
    observed["audio_files"][category] = "drift"
    assert module.compare_shapes(expected, observed) == [f"audio_files: {category} differs"]


@pytest.mark.parametrize("change", [
    lambda t: setattr(t.c.language, "nullable", True),
    lambda t: setattr(t.c.language, "type", sa.String(100)),
    lambda t: setattr(t.c.language, "server_default", sa.DefaultClause("en")),
    lambda t: t.append_column(sa.Column("unexpected", sa.Integer())),
])
def test_column_drift(change):
    metadata = sa.MetaData()
    module.registered_metadata().tables["audio_files"].to_metadata(metadata)
    original = module.registered_metadata().tables["transcripts"]
    table = original.to_metadata(metadata)
    before = module.table_signature(table)
    change(table)
    assert module.compare_shapes({"transcripts": before},
                                 {"transcripts": module.table_signature(table)})


def inspector_fixture():
    inspector = MagicMock()
    inspector.get_table_names.return_value = sorted(module.TABLES)
    inspector.get_view_names.return_value = []
    inspector.get_materialized_view_names.return_value = []
    inspector.get_sequence_names.return_value = []
    inspector.get_foreign_table_names.return_value = []
    inspector.get_enums.return_value = [{"schema": "public", "name": "audiostatus",
                                         "labels": ["UPLOADED", "TRANSCRIBING", "COMPLETED", "FAILED"]}]
    return inspector


@pytest.mark.parametrize("extra", ["audio", "unexpected", "alembic_version"])
def test_extra_table_refusal(extra):
    inspector = inspector_fixture()
    inspector.get_table_names.return_value.append(extra)
    with patch.object(sa, "inspect", return_value=inspector), pytest.raises(MigrationSafetyError):
        module.inspect_schema(MagicMock())


def test_legacy_audio_explicitly_classified_without_inspecting_rows():
    inspector = inspector_fixture()
    inspector.get_table_names.return_value.append("audio")
    connection = MagicMock()
    connection.scalar.return_value = False

    def reflect(metadata, **kwargs):
        for table in module.registered_metadata().sorted_tables:
            table.to_metadata(metadata, schema="public", referred_schema_fn=lambda *args: "public")

    with patch.object(sa, "inspect", return_value=inspector), patch.object(sa.MetaData, "reflect", reflect):
        result = module.inspect_schema(connection, allow_legacy_audio=True)
    assert result["legacy_audio"] == "acknowledged unmanaged table"
    assert result["stamped"] is False
    assert result["data_validated"] is False


def test_enum_label_drift_refused():
    inspector = inspector_fixture()
    inspector.get_enums.return_value[0]["labels"][0] = "uploaded"
    with patch.object(sa, "inspect", return_value=inspector), pytest.raises(MigrationSafetyError, match="Enum"):
        module.inspect_schema(MagicMock())


def test_graph_identity_checked_before_connecting():
    with patch.object(module, "verify_revision", side_effect=MigrationSafetyError("mismatch")), patch.object(
        module, "engine_for"
    ) as engine, pytest.raises(MigrationSafetyError):
        module.preflight({})
    engine.assert_not_called()


def test_preflight_transaction_is_read_only_and_checks_target():
    environment = {"ACS_MIGRATION_TEST_DATABASE_URL": "postgresql+psycopg2://acs_test_v1_migration_runner@localhost/acs_test_v2_migration_disposable",
                   "ACS_MIGRATION_TEST_CONFIRM_DATABASE": "acs_test_v2_migration_disposable"}
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    connection.scalar.return_value = "acs_test_v2_migration_disposable"
    with patch.object(module, "engine_for", return_value=engine), patch.object(module, "verify_connection"), patch.object(module, "inspect_schema") as inspect:
        module.preflight(environment)
    assert str(connection.execute.call_args.args[0]) == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    inspect.assert_called_once_with(connection, allow_legacy_audio=False)
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("key,value", [
    ("ACS_MIGRATION_TEST_CONFIRM_DATABASE", "other"),
    ("ACS_MIGRATION_TEST_DATABASE_URL", "postgresql+psycopg2://acs_test_v1_migration_runner@remote/acs_test_v2_migration_disposable"),
    ("ACS_MIGRATION_TEST_DATABASE_URL", "sqlite:///acs_test_migrations"),
    ("ACS_MIGRATION_TEST_DATABASE_URL", "postgresql+psycopg2://acs_test_v1_migration_runner@localhost/acs_test_v2_migration_disposable?options=secret"),
    ("PGOPTIONS", "secret"), ("PGHOSTADDR", "secret"), ("PGSERVICE", "secret"),
])
def test_unsafe_target_overrides(key, value):
    environment = {"ACS_MIGRATION_TEST_DATABASE_URL": "postgresql+psycopg2://acs_test_v1_migration_runner@localhost/acs_test_v2_migration_disposable",
                   "ACS_MIGRATION_TEST_CONFIRM_DATABASE": "acs_test_v2_migration_disposable", key: value}
    with pytest.raises(MigrationSafetyError):
        target_url(environment)


def test_populated_downgrade_refuses_before_any_drop():
    revision = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(module.BASELINE).module
    with patch.object(revision.context, "is_offline_mode", return_value=False), patch.object(
        revision.op, "get_bind"
    ) as bind, patch.object(revision.op, "drop_table") as drop:
        bind.return_value.scalar.return_value = True
        with pytest.raises(RuntimeError, match="Populated"):
            revision.downgrade()
        assert "LOCK TABLE" in str(bind.return_value.execute.call_args.args[0])
        drop.assert_not_called()


def test_offline_downgrade_refuses_before_accessing_database():
    revision = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(module.BASELINE).module
    with patch.object(revision.context, "is_offline_mode", return_value=True), patch.object(
        revision.op, "get_bind"
    ) as bind, pytest.raises(RuntimeError, match="online"):
        revision.downgrade()
    bind.assert_not_called()


def test_empty_downgrade_order_and_enum_drop():
    revision = ScriptDirectory.from_config(Config("alembic.ini")).get_revision(module.BASELINE).module
    with patch.object(revision.context, "is_offline_mode", return_value=False), patch.object(
        revision.op, "get_bind"
    ) as bind, patch.object(revision.op, "drop_table") as drop, patch.object(postgresql.ENUM, "drop") as enum_drop:
        bind.return_value.scalar.return_value = False
        revision.downgrade()
    assert [call.args[0] for call in drop.call_args_list] == ["soap_notes", "transcripts", "audio_files"]
    assert bind.return_value.scalar.call_count == 3
    enum_drop.assert_called_once_with(bind.return_value, checkfirst=False)


def test_cli_suppresses_unexpected_connection_error(capsys):
    with patch("sys.argv", ["preflight"]), patch.object(
        module, "preflight", side_effect=RuntimeError("credential-sentinel")
    ):
        assert module.main() == 1
    assert "credential-sentinel" not in capsys.readouterr().out


def test_revision_graph_mismatch_refused():
    with patch.object(module, "ScriptDirectory") as scripts:
        scripts.from_config.return_value.get_heads.return_value = ["unexpected"]
        with pytest.raises(MigrationSafetyError, match="graph"):
            module.verify_revision()


@pytest.mark.parametrize("method", ["get_view_names", "get_materialized_view_names",
                                    "get_sequence_names", "get_foreign_table_names"])
def test_unexpected_namespace_object_refused(method):
    inspector = inspector_fixture()
    getattr(inspector, method).return_value = ["unexpected"]
    with patch.object(sa, "inspect", return_value=inspector), pytest.raises(MigrationSafetyError):
        module.inspect_schema(MagicMock())


def test_catalog_behavior_refused():
    connection = MagicMock()
    connection.scalar.return_value = True
    with patch.object(sa, "inspect", return_value=inspector_fixture()), pytest.raises(
        MigrationSafetyError, match="database behavior"
    ):
        module.inspect_schema(connection)
