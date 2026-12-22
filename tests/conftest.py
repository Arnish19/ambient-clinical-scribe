import csv
import importlib
import socket

import pytest
from fastapi.testclient import TestClient

from tests.support import isolated_v1


def pytest_addoption(parser):
    parser.addoption("--run-database", action="store_true", help="Enable guarded disposable PostgreSQL tests")
    parser.addoption("--run-real-models", action="store_true", help="Enable approved-audio real inference smoke test")


def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.get_closest_marker("database") and not config.getoption("--run-database"):
            item.add_marker(pytest.mark.skip(reason="Requires --run-database and disposable target confirmation"))
        if item.get_closest_marker("real_models") and not config.getoption("--run-real-models"):
            item.add_marker(pytest.mark.skip(reason="Requires --run-real-models and approved audio"))


@pytest.fixture(autouse=True)
def no_fast_network(monkeypatch, request):
    if request.node.get_closest_marker("database") or request.node.get_closest_marker("real_models"):
        return

    def denied(*args, **kwargs):
        raise AssertionError("Network access is forbidden in fast tests.")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)


@pytest.fixture
def v1(tmp_path):
    with isolated_v1(tmp_path) as runtime:
        yield runtime


@pytest.fixture
def client(v1):
    with TestClient(v1.app) as test_client:
        yield test_client


@pytest.fixture
def local_icd_catalog(v1, monkeypatch, tmp_path):
    """Supply fictional six-column data through the production CSV loader."""
    rows = [
        ("RDEMO", "1", "RDEMO1", "Fictional chest pain, unspecified"),
        ("RDEMO", "2", "RDEMO2", "Fictional chest pain on breathing"),
        ("RDEMO", "3", "RDEMO3", "Fictional cough"),
        ("EDEMO", "1", "EDEMO1", "Fictional named syndrome"),
    ]
    catalog = tmp_path / "synthetic-catalog.csv"
    with catalog.open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows((*row, row[-1], "Fictional symptom group") for row in rows)
    monkeypatch.setattr(importlib.import_module("app.core.icd_cache"), "CATALOG_PATH", catalog)
    return catalog
