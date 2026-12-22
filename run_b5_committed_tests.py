"""Protected host launcher for the B5-only committed execution suite."""
import getpass
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import warnings

from sqlalchemy import URL

from migrations.safety import TEST_DATABASE, TEST_ROLE
from tests.database.b5_committed_harness import APPROVAL, TEST_MODULE

ROOT = Path(__file__).resolve().parent
CONFIRMATION = f"RUN B5 COMMITTED {TEST_DATABASE}"


def launch_environment(environment, password):
    result = {key: value for key, value in environment.items()
              if not key.startswith(("PG", "PYTEST_", "ACS_MIGRATION_TEST_", "ACS_TEST_"))}
    result.update({
        APPROVAL: TEST_DATABASE,
        "ACS_MIGRATION_TEST_CONFIRM_DATABASE": TEST_DATABASE,
        "ACS_MIGRATION_TEST_DATABASE_URL": URL.create("postgresql+psycopg2",
            username=TEST_ROLE, password=password, host="127.0.0.1", port=5432,
            database=TEST_DATABASE).render_as_string(hide_password=False),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    })
    return result


def main():
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        print("B5 committed tests require an interactive terminal and the fixed launcher.")
        return 2
    try:
        if input(f"Type {CONFIRMATION} to authorize this disposable-database run: ") != CONFIRMATION:
            print("B5 committed approval was not supplied.")
            return 2
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Restricted migration test role password: ")
        if not password:
            print("An explicit test role password is required.")
            return 2
        with TemporaryDirectory(prefix="acs-b5-committed-") as directory:
            return subprocess.call(
                [sys.executable, "-I", "-m", "pytest", "-c", str(ROOT / "pytest.ini"),
                 str(ROOT / TEST_MODULE), "--run-database", "-x", "-q", "--tb=no",
                 "--show-capture=no", "-rN"],
                cwd=directory, env=launch_environment(os.environ, password),
            )
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("B5 launcher interrupted or unable to read approval privately. Verify the disposable catalog before retrying.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
