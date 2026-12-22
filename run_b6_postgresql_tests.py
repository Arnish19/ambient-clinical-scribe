"""Protected launcher for one separately authorized B6 PostgreSQL suite."""
import getpass
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import warnings

from sqlalchemy import URL

from migrations.safety import TEST_DATABASE, TEST_ROLE
from tests.database.b6_harness import MODULES

ROOT = Path(__file__).resolve().parent


def confirmation(mode):
    return f'RUN B6 {mode.upper()} {TEST_DATABASE}'


def launch_environment(environment, mode, password):
    # Do not pass application DB URLs, libpq overrides, plugins or old approvals.
    result = {key: value for key, value in environment.items()
              if key in {'PATH', 'LANG', 'TZ'} or key.startswith('LC_')}
    result.update({
        MODULES[mode][0]: TEST_DATABASE,
        'ACS_MIGRATION_TEST_CONFIRM_DATABASE': TEST_DATABASE,
        'ACS_MIGRATION_TEST_DATABASE_URL': URL.create(
            'postgresql+psycopg2', username=TEST_ROLE, password=password,
            host='127.0.0.1', port=5432, database=TEST_DATABASE,
        ).render_as_string(hide_password=False),
        'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1',
    })
    return result


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in MODULES or not sys.stdin.isatty():
        print('Use an interactive terminal and select rollback or committed.')
        return 2
    mode = sys.argv[1]
    phrase = confirmation(mode)
    try:
        if input(f'Type {phrase} to authorize the dedicated disposable target: ') != phrase:
            print('Exact B6 authorization required.')
            return 2
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            password = getpass.getpass('Restricted migration test role password: ')
        if not password:
            print('An explicit password is required.')
            return 2
        with TemporaryDirectory(prefix='acs-b6-postgresql-') as directory:
            return subprocess.call(
                [sys.executable, '-I', '-m', 'pytest', '-c', str(ROOT / 'pytest.ini'),
                 str(ROOT / MODULES[mode][1]), '--run-database', '-x', '-q',
                 '--tb=no', '--show-capture=no', '-rN'],
                cwd=directory, env=launch_environment(os.environ, mode, password),
            )
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print('B6 launcher interrupted or unable to read private approval. Inspect the disposable catalog.')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
