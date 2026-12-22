"""Guard tests also run via stdlib unittest when pytest is unavailable."""

import tempfile
import unittest
from pathlib import Path

from tests.support import (
    SafetyError, disposable_database_url, disposable_upload_directory,
    safe_test_engine, verify_database,
)


class DisposableResourceGuards(unittest.TestCase):
    def database_environment(self, name="acs_test_fixture"):
        return {"ACS_TEST_DATABASE_URL": f"postgresql+psycopg2://test@127.0.0.1/{name}",
                "ACS_TEST_DISPOSABLE_DATABASE": name}

    def test_valid_explicit_loopback_target(self):
        url = disposable_database_url(self.database_environment())
        self.assertEqual(url.database, "acs_test_fixture")

    def test_rejects_normal_databases_even_if_confirmed(self):
        for name in ("clinical_scribe", "ambient_clinical_scribe", "postgres",
                     "clinical_scribe_v1_smoke_20261112"):
            with self.subTest(name=name), self.assertRaises(SafetyError):
                disposable_database_url(self.database_environment(name))

    def test_no_fallback_or_implicit_confirmation(self):
        for environment in ({}, {"DATABASE_URL": "not-used"},
                            {"ACS_TEST_DATABASE_URL": self.database_environment()["ACS_TEST_DATABASE_URL"]}):
            with self.subTest(), self.assertRaises(SafetyError):
                disposable_database_url(environment)

    def test_rejects_remote_hosts_other_drivers_query_redirects_and_libpq_overrides(self):
        for url in (
            "postgresql+psycopg2://test@remote.invalid/acs_test_fixture",
            "postgresql://test@localhost/acs_test_fixture",
            "sqlite:///acs_test_fixture",
            "postgresql+psycopg2://test@localhost/acs_test_fixture?service=other",
        ):
            environment = self.database_environment()
            environment["ACS_TEST_DATABASE_URL"] = url
            with self.subTest(), self.assertRaises(SafetyError):
                disposable_database_url(environment)
        for key in ("PGSERVICE", "PGSERVICEFILE", "PGOPTIONS", "PGHOSTADDR"):
            environment = self.database_environment()
            environment[key] = "redirect"
            with self.subTest(key=key), self.assertRaises(SafetyError):
                disposable_database_url(environment)

    def test_errors_do_not_echo_invalid_url(self):
        sentinel = "DO_NOT_ECHO_SYNTHETIC_SENTINEL"
        try:
            disposable_database_url({"ACS_TEST_DATABASE_URL": sentinel})
        except SafetyError as error:
            self.assertNotIn(sentinel, str(error))
        else:
            self.fail("Malformed target accepted")

    def test_confirmed_upload_directory_and_rejection_cases(self):
        with tempfile.TemporaryDirectory(prefix="acs_test_") as raw:
            path = Path(raw).resolve()
            environment = {"ACS_TEST_UPLOAD_DIRECTORY": str(path),
                           "ACS_TEST_DISPOSABLE_UPLOAD_DIRECTORY": str(path)}
            self.assertEqual(disposable_upload_directory(environment), path)
            for invalid in ({}, {"ACS_TEST_UPLOAD_DIRECTORY": str(path)},
                            {"ACS_TEST_UPLOAD_DIRECTORY": "relative", "ACS_TEST_DISPOSABLE_UPLOAD_DIRECTORY": "relative"}):
                with self.subTest(), self.assertRaises(SafetyError):
                    disposable_upload_directory(invalid)

    def test_upload_symlinks_are_rejected(self):
        with tempfile.TemporaryDirectory(prefix="acs_test_") as raw:
            target = Path(raw) / "acs_test_target"
            target.mkdir()
            link = Path(raw) / "acs_test_link"
            link.symlink_to(target, target_is_directory=True)
            with self.assertRaises(SafetyError):
                disposable_upload_directory({"ACS_TEST_UPLOAD_DIRECTORY": str(link),
                                             "ACS_TEST_DISPOSABLE_UPLOAD_DIRECTORY": str(link)})

    def test_actual_database_must_match_confirmation(self):
        class WrongDatabase:
            def scalar(self, statement):
                return "clinical_scribe"

        with self.assertRaises(SafetyError):
            verify_database(WrongDatabase(), "acs_test_fixture")

    def test_schema_injection_is_rejected_before_engine_creation(self):
        with self.assertRaises(SafetyError):
            safe_test_engine(self.database_environment(), schema="acs_test_bad;public")
