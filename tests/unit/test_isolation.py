"""Regression coverage for fixture-controlled process state; no real services."""

import hashlib
import json
import os
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import Mock, patch

import pytest

from tests import support


def controlled_modules():
    return {name: module for name, module in sys.modules.items()
            if name == "app" or name.startswith("app.")
            or name in {"faster_whisper", "ollama"}}


def state():
    # Compare environment integrity without putting credential values in failures.
    environment_hash = hashlib.sha256(json.dumps(sorted(os.environ.items())).encode()).hexdigest()
    return controlled_modules(), tuple(sys.path), Path.cwd(), environment_hash


def assert_restored(before):
    modules, path, cwd, environment_hash = state()
    old_modules, old_path, old_cwd, old_environment_hash = before
    if modules.keys() != old_modules.keys() or any(
        modules[name] is not old_modules[name] for name in modules
    ):
        pytest.fail("Fixture-controlled module entries were not restored exactly.", pytrace=False)
    if (path, cwd, environment_hash) != (old_path, old_cwd, old_environment_hash):
        pytest.fail("Import path, working directory or environment changed after fixture exit.", pytrace=False)


@pytest.fixture(autouse=True)
def restore_after_regression_probe():
    # Keep a failing RED probe from contaminating later tests or importing the
    # real logger. This is independent of the helper being tested.
    modules = controlled_modules()
    path = list(sys.path)
    cwd = Path.cwd()
    try:
        yield
    finally:
        os.chdir(cwd)
        sys.path[:] = path
        for name in controlled_modules():
            sys.modules.pop(name, None)
        sys.modules.update(modules)


@pytest.mark.parametrize("preload", ["absent", "present", "blocked"])
def test_restores_present_absent_and_none_module_entries(tmp_path, monkeypatch, preload):
    names = ("app", "app.core", "app.core.config", "app.core.logger", "faster_whisper", "ollama")
    for name in names:
        if preload == "absent":
            monkeypatch.delitem(sys.modules, name, raising=False)
        else:
            monkeypatch.setitem(sys.modules, name, ModuleType(name) if preload == "present" else None)
    before = state()
    with support.isolated_v1(tmp_path) as runtime:
        assert runtime.config.settings.DEBUG is False
        with pytest.raises(AssertionError, match="Database access is forbidden"):
            runtime.session.engine.connect()
    assert_restored(before)


def test_body_exception_restores_environment_and_import_state(tmp_path):
    before = state()
    with pytest.raises(RuntimeError, match="synthetic body failure"):
        with support.isolated_v1(tmp_path):
            os.environ["APP_NAME"] = "Synthetic body setting"
            raise RuntimeError("synthetic body failure")
    assert_restored(before)


def test_prompt_setup_exception_restores_state(tmp_path, monkeypatch):
    before = state()
    monkeypatch.setattr(support.shutil, "copyfile", Mock(side_effect=OSError("synthetic copy failure")))
    with pytest.raises(OSError, match="synthetic copy failure"):
        with support.isolated_v1(tmp_path):
            pytest.fail("Failed setup entered the body")
    assert_restored(before)


def test_import_exception_disposes_inert_engine_and_restores_state(tmp_path, monkeypatch):
    before = state()
    original_import = support.importlib.import_module
    dispose = Mock()

    def importing(name):
        if name == "app.main":
            raise ImportError("synthetic import failure")
        module = original_import(name)
        if name == "app.database.session":
            monkeypatch.setattr(module.engine, "dispose", dispose)
        return module

    monkeypatch.setattr(support.importlib, "import_module", importing)
    with pytest.raises(ImportError, match="synthetic import failure"):
        with support.isolated_v1(tmp_path):
            pytest.fail("Failed import entered the body")
    assert_restored(before)
    dispose.assert_called_once_with()


def test_repeated_invocation_with_same_directory_restores_state(tmp_path):
    before = state()
    for _ in range(2):
        with support.isolated_v1(tmp_path):
            pass
        assert_restored(before)


def test_nested_context_preserves_original_settings_cache(tmp_path):
    before = state()
    with support.isolated_v1(tmp_path / "outer") as outer:
        settings = outer.config.get_settings()
        cache_info = outer.config.get_settings.cache_info()
        outer_state = state()
        with support.isolated_v1(tmp_path / "inner") as inner:
            assert inner.config is not outer.config
            assert inner.config.settings is not settings
        assert_restored(outer_state)
        assert outer.config.settings is settings
        assert outer.config.get_settings.cache_info() == cache_info
        assert outer.config.get_settings() is settings
    assert_restored(before)


def test_disposal_exception_still_restores_state(tmp_path):
    before = state()
    patcher = None
    try:
        with pytest.raises(RuntimeError, match="synthetic disposal failure"):
            with support.isolated_v1(tmp_path) as runtime:
                patcher = patch.object(runtime.session.engine, "dispose", side_effect=RuntimeError("synthetic disposal failure"))
                patcher.start()
    finally:
        if patcher is not None:
            patcher.stop()
    assert_restored(before)
