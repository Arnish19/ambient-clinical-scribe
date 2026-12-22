"""Offline tests for the B6-only guard and protected launcher."""
from unittest.mock import Mock

import pytest

import run_b6_postgresql_tests as launcher
from migrations.safety import TEST_DATABASE, TEST_ROLE, target_url
from tests.database import b6_harness as harness


@pytest.mark.parametrize('mode', ['rollback', 'committed'])
def test_b6_approval_is_mode_specific_and_excludes_older_approvals(mode):
    own = {harness.MODULES[mode][0]: TEST_DATABASE}
    assert harness.approved(True, own, mode)
    assert not harness.approved(False, own, mode)
    assert not harness.approved(True, {harness.MODULES[mode][0]: 'other'}, mode)
    for conflicting in (
        harness.MODULES['committed' if mode == 'rollback' else 'rollback'][0],
        harness.inventory.APPROVAL, *harness.inventory.OLDER_APPROVALS,
    ):
        assert not harness.approved(True, {conflicting: TEST_DATABASE}, mode)
        assert not harness.approved(True, own | {conflicting: TEST_DATABASE}, mode)


@pytest.mark.parametrize('mode', ['rollback', 'committed'])
def test_launcher_confirms_one_mode_and_uses_fixed_disposable_target(monkeypatch, mode):
    inherited = {name: 'inherited' for name in (
        'DATABASE_URL', 'PGHOSTADDR', 'PGOPTIONS', 'PGSERVICE', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS',
        harness.inventory.APPROVAL, *harness.inventory.OLDER_APPROVALS,
        harness.ROLLBACK_APPROVAL, harness.COMMITTED_APPROVAL,
    )}
    monkeypatch.setattr(launcher.sys, 'argv', ['run_b6_postgresql_tests.py', mode])
    monkeypatch.setattr(launcher.sys, 'stdin', Mock(isatty=Mock(return_value=True)))
    monkeypatch.setattr(launcher.os, 'environ', inherited)
    monkeypatch.setattr('builtins.input', lambda _: launcher.confirmation(mode))
    monkeypatch.setattr(launcher.getpass, 'getpass', lambda _: 'synthetic@:/password')
    call = Mock(return_value=0)
    monkeypatch.setattr(launcher.subprocess, 'call', call)

    assert launcher.main() == 0
    argv = call.call_args.args[0]
    environment = call.call_args.kwargs['env']
    assert argv.count('--run-database') == 1 and '--run-real-models' not in argv
    assert [arg for arg in argv if arg.endswith('.py')] == [str(launcher.ROOT / harness.MODULES[mode][1])]
    assert {'-I', '--tb=no', '--show-capture=no'} <= set(argv)
    assert all('synthetic' not in arg for arg in argv)
    assert set(inherited) & set(environment) == {harness.MODULES[mode][0]}
    assert harness.approved(True, environment, mode)
    url = target_url(environment)
    assert (url.host, url.port, url.database, url.username, url.password) == (
        '127.0.0.1', 5432, TEST_DATABASE, TEST_ROLE, 'synthetic@:/password',
    )


def test_rollback_phrase_does_not_authorize_committed_launcher(monkeypatch):
    monkeypatch.setattr(launcher.sys, 'argv', ['run_b6_postgresql_tests.py', 'committed'])
    monkeypatch.setattr(launcher.sys, 'stdin', Mock(isatty=Mock(return_value=True)))
    monkeypatch.setattr('builtins.input', lambda _: launcher.confirmation('rollback'))
    password, call = Mock(), Mock()
    monkeypatch.setattr(launcher.getpass, 'getpass', password)
    monkeypatch.setattr(launcher.subprocess, 'call', call)
    assert launcher.main() == 2
    password.assert_not_called()
    call.assert_not_called()


def test_older_approval_never_reaches_b6_connection_factory(monkeypatch):
    monkeypatch.setattr(harness.os, 'environ', {harness.inventory.APPROVAL: TEST_DATABASE})
    target, engine = Mock(), Mock()
    monkeypatch.setattr(harness, 'target_url', target)
    monkeypatch.setattr(harness, 'engine_for', engine)
    request = Mock()
    request.config.getoption.return_value = True
    with pytest.raises(pytest.skip.Exception, match='Separate B6 committed authorization'):
        with harness.database(request, 'committed'):
            pytest.fail('Missing B6 approval was accepted.')
    target.assert_not_called()
    engine.assert_not_called()
