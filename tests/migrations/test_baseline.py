import io

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from migrations.safety import MigrationSafetyError, target_url


def test_single_frozen_baseline():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_heads() == ["0030_review_icd_items"]
    assert scripts.get_revision("0030_review_icd_items").down_revision == "002b5_attempt_execution"
    assert scripts.get_revision("002b5_attempt_execution").down_revision == "002b4_processing_intent"
    assert scripts.get_revision("002b4_processing_intent").down_revision == "002b2_transcript_segments"
    assert scripts.get_revision("002b2_transcript_segments").down_revision == "002b1_shared_foundation"
    assert scripts.get_revision("002b1_shared_foundation").down_revision == "002b0_v1_baseline"
    assert scripts.get_revision("002b0_v1_baseline").down_revision is None


@pytest.mark.parametrize("environment", [
    {}, {"DATABASE_URL": "secret"},
    {"ACS_MIGRATION_TEST_DATABASE_URL": "secret"},
    {"ACS_MIGRATION_TEST_DATABASE_URL": "postgresql+psycopg2://localhost/clinical_scribe",
     "ACS_MIGRATION_TEST_CONFIRM_DATABASE": "clinical_scribe"},
])
def test_target_fails_closed_without_exposing_values(environment):
    with pytest.raises(MigrationSafetyError) as error:
        target_url(environment)
    assert "secret" not in str(error.value)


def test_offline_upgrade_has_exact_v1_shape(monkeypatch):
    monkeypatch.setenv("ACS_MIGRATION_TEST_DATABASE_URL", "postgresql+psycopg2://acs_test_v1_migration_runner@localhost/acs_test_v2_migration_disposable")
    monkeypatch.setenv("ACS_MIGRATION_TEST_CONFIRM_DATABASE", "acs_test_v2_migration_disposable")
    output = io.StringIO()
    config = Config("alembic.ini", output_buffer=output)
    command.upgrade(config, "002b0_v1_baseline", sql=True)
    sql = output.getvalue()
    for table in ("audio_files", "transcripts", "soap_notes"):
        assert f"CREATE TABLE public.{table}" in sql
    assert "CREATE TYPE public.audiostatus AS ENUM ('UPLOADED', 'TRANSCRIBING', 'COMPLETED', 'FAILED')" in sql
    assert "DEFAULT" not in sql
    assert "IF NOT EXISTS" not in sql
    assert "secret" not in sql
    assert "consultations" not in sql


def test_missing_url_refuses_offline_execution(monkeypatch):
    from alembic.util import CommandError

    monkeypatch.delenv("ACS_MIGRATION_TEST_DATABASE_URL", raising=False)
    with pytest.raises(CommandError, match="details suppressed"):
        command.upgrade(Config("alembic.ini"), "002b0_v1_baseline", sql=True)
