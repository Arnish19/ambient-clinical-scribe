import pytest
from pydantic import ValidationError


def test_required_fields_are_validated_without_reading_private_dotenv(v1, monkeypatch):
    monkeypatch.delenv("DATABASE_URL")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(ValidationError) as caught:
        v1.config.Settings(_env_file=None)
    fields = {error["loc"][0] for error in caught.value.errors(include_input=False)}
    assert fields == {"DATABASE_URL"}


def test_local_configuration_requires_no_gemini_key(v1, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    settings = v1.config.Settings(_env_file=None)
    assert settings.DATABASE_URL == v1.config.settings.DATABASE_URL
    assert "GEMINI_API_KEY" not in v1.config.Settings.model_fields


def test_environment_overrides_synthetic_dotenv_and_ignores_extra_fields(v1, monkeypatch, tmp_path):
    dotenv = tmp_path / "synthetic.env"
    dotenv.write_text("APP_NAME=Dotenv fixture\nUNRELATED_FIXTURE_FIELD=ignored\n")
    monkeypatch.setenv("APP_NAME", "Environment fixture")
    assert v1.config.Settings(_env_file=dotenv).APP_NAME == "Environment fixture"
    monkeypatch.delenv("APP_NAME")
    assert v1.config.Settings(_env_file=dotenv).APP_NAME == "Dotenv fixture"


def test_typed_environment_values_and_cached_settings(v1, monkeypatch):
    monkeypatch.setenv("PORT", "8100")
    monkeypatch.setenv("DEBUG", "false")
    settings = v1.config.Settings(_env_file=None)
    assert settings.PORT == 8100
    assert settings.DEBUG is False
    assert v1.config.get_settings() is v1.config.get_settings()


def test_invalid_integer_setting_is_rejected(v1, monkeypatch):
    monkeypatch.setenv("MAX_AUDIO_SIZE_MB", "not-an-integer")
    with pytest.raises(ValidationError) as caught:
        v1.config.Settings(_env_file=None)
    assert any(error["loc"] == ("MAX_AUDIO_SIZE_MB",)
               for error in caught.value.errors(include_input=False))
