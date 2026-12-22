"""Test-only bootstrap and fail-closed resource guards. No application imports."""

import importlib
import os
import re
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import sqlalchemy
from sqlalchemy.engine import make_url

from migrations.safety import PROTECTED_DATABASES

ROOT = Path(__file__).resolve().parents[1]
REAL_CREATE_ENGINE = sqlalchemy.create_engine
SETTING_NAMES = {
    "APP_NAME", "APP_VERSION", "DEBUG", "HOST", "PORT", "DATABASE_URL",
    "UPLOAD_DIRECTORY", "MAX_AUDIO_SIZE_MB", "LOG_LEVEL",
    "WHISPER_MODEL",
}


class SafetyError(ValueError):
    """Messages must never include URLs, credentials or clinical content."""


def disposable_database_url(environ):
    """No fallback to DATABASE_URL; require matching name and loopback host."""
    try:
        url = make_url(environ.get("ACS_TEST_DATABASE_URL", ""))
    except Exception:
        raise SafetyError("A valid explicit test database URL is required.") from None
    name = url.database or ""
    if (
        url.drivername != "postgresql+psycopg2"
        or not re.fullmatch(r"acs_test_[a-z0-9_]+", name)
        or name in PROTECTED_DATABASES
        or environ.get("ACS_TEST_DISPOSABLE_DATABASE") != name
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.query
    ):
        raise SafetyError("Refusing an unconfirmed or unsafe PostgreSQL test target.")
    # Do not allow libpq environment variables to redirect the explicit target.
    if any(environ.get(key) for key in ("PGSERVICE", "PGSERVICEFILE", "PGOPTIONS", "PGHOSTADDR")):
        raise SafetyError("Clear libpq service/options/host-address overrides for tests.")
    return url


def disposable_upload_directory(environ):
    raw = environ.get("ACS_TEST_UPLOAD_DIRECTORY", "")
    path = Path(raw)
    if (
        not path.is_absolute()
        or not path.is_dir()
        or path.resolve() != path
        or not re.fullmatch(r"acs_test_[a-z0-9_]+", path.name)
        or environ.get("ACS_TEST_DISPOSABLE_UPLOAD_DIRECTORY") != str(path)
        or path == ROOT
        or ROOT in path.parents
    ):
        raise SafetyError("An existing, confirmed, separate test upload directory is required.")
    return path


def safe_test_engine(environ, *, schema=None):
    url = disposable_database_url(environ)
    options = "-cstatement_timeout=30000 -clock_timeout=5000"
    if schema is not None:
        if not re.fullmatch(r"acs_test_[a-z0-9_]+", schema):
            raise SafetyError("Unsafe test schema name.")
        options += f" -csearch_path={schema}"
    return REAL_CREATE_ENGINE(
        url, echo=False, hide_parameters=True,
        connect_args={"connect_timeout": 5, "options": options},
    )


def verify_database(connection, expected_name):
    from sqlalchemy import text

    actual = connection.scalar(text("SELECT current_database()"))
    if actual != expected_name:
        raise SafetyError("Connected database does not match the confirmed disposable target.")


def deny_database(*args, **kwargs):
    raise AssertionError("Database access is forbidden in fast tests.")


class NoDatabase:
    def __getattr__(self, name):
        return deny_database


@contextmanager
def isolated_v1(directory):
    """Reimport V1 with synthetic settings, no file logger and no model/network IO.

    This is process-global and intentionally not safe for threaded parallel tests.
    PostgreSQL tests use an independent guarded engine, not this inert engine.
    """
    directory = Path(directory)
    saved_modules = {
        key: value for key, value in sys.modules.items()
        if key == "app" or key.startswith("app.")
    }
    missing = object()
    substitutes = {}
    for name in ("faster_whisper", "ollama", "app.core.logger"):
        substitutes[name] = sys.modules.get(name, missing)
    whisper = ModuleType("faster_whisper")
    whisper.WhisperModel = Mock(return_value=SimpleNamespace(transcribe=Mock(
        side_effect=AssertionError("Configure a synthetic transcription result.")
    )))
    ollama = ModuleType("ollama")
    ollama.chat = Mock(side_effect=AssertionError("Unmocked Ollama call."))
    logger = ModuleType("app.core.logger")
    logger.logger = Mock()
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() not in SETTING_NAMES}
    environment.update({
        "DATABASE_URL": "postgresql+psycopg2://test@127.0.0.1/acs_test_inert",
        "DEBUG": "false", "UPLOAD_DIRECTORY": str(directory / "uploads"),
    })
    prompts = directory / "app" / "prompts"
    previous_cwd = Path.cwd()
    previous_path = list(sys.path)
    engine = None

    def inert_engine(*args, **kwargs):
        nonlocal engine
        kwargs["creator"] = deny_database
        engine = REAL_CREATE_ENGINE(*args, **kwargs)
        return engine

    try:
        for key in saved_modules:
            del sys.modules[key]
        sys.modules.update({
            "faster_whisper": whisper, "ollama": ollama, "app.core.logger": logger,
        })
        prompts.mkdir(parents=True, exist_ok=True)
        for name in ("soap_prompt.txt", "icd_prompt.txt"):
            shutil.copyfile(ROOT / "app" / "prompts" / name, prompts / name)
        sys.path.insert(0, str(ROOT))
        os.chdir(directory)
        with patch.dict(os.environ, environment, clear=True), patch.object(
            sqlalchemy, "create_engine", inert_engine
        ):
            modules = {}
            for alias, name in {
                "config": "app.core.config", "files": "app.utils.file_utils",
                "models": "app.database.models", "base": "app.database.base",
                "session": "app.database.session", "upload": "app.services.audio.upload_service",
                "whisper": "app.services.transcript.whisper_service",
                "soap": "app.services.soap.soap_service", "icd": "app.services.icd.icd_service",
                "report": "app.services.report.report_service", "main": "app.main",
            }.items():
                modules[alias] = importlib.import_module(name)
            engine = modules["session"].engine

            def no_db_dependency():
                yield NoDatabase()

            app = modules["main"].app
            app.dependency_overrides[modules["session"].get_db] = no_db_dependency
            yield SimpleNamespace(**modules, app=app, model=whisper.WhisperModel.return_value)
    finally:
        try:
            if engine is not None:
                engine.dispose()
        finally:
            os.chdir(previous_cwd)
            sys.path[:] = previous_path
            for key in list(sys.modules):
                if key == "app" or key.startswith("app."):
                    del sys.modules[key]
            for name, old in substitutes.items():
                if old is missing:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = old
            sys.modules.update(saved_modules)
