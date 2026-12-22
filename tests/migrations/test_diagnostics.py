"""Offline diagnostic confidentiality and guarded-environment integration."""
import runpy
import traceback
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from alembic import context
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy.dialects import postgresql

from migrations.diagnostics import (BASE_MESSAGE, PopulatedExecutionDowngradeRefused,
                                    diagnostic_mode, failure_message)
from migrations.preflight import EXECUTION, PROCESSING
from migrations.safety import MigrationSafetyError,_WORKFLOW_PERMIT
from migrations.workflow import configuration, run_migration

SENTINEL='SYNTHETIC_PRIVATE_VALUE_DO_NOT_RENDER'


class DriverFailure(Exception):
    pgcode='42601'
    def __str__(self): raise AssertionError('Raw driver error must never be rendered')
    def __repr__(self): raise AssertionError('Raw driver repr must never be rendered')


def database_error(code='42601'):
    original=DriverFailure(SENTINEL);original.pgcode=code
    return sa.exc.ProgrammingError(SENTINEL,{'private':SENTINEL},original)


def test_default_wrapper_message_remains_exact_and_never_renders_error():
    assert failure_message(database_error(),'migration_execution',enabled=False)==\
        'Migration refused or failed; target details suppressed.'


@pytest.mark.parametrize('error,stage,category,state',[
    (MigrationSafetyError(SENTINEL),'command_guard','guard_rejected','not_available'),
    (database_error(),'migration_execution','database_error','42601'),
    (database_error('55006'),'migration_execution','database_error','55006'),
    (sa.exc.InvalidRequestError(SENTINEL),'metadata_registration','sqlalchemy_error','not_available'),
    (RuntimeError(SENTINEL),'migration_execution','python_error','not_available'),
])
def test_only_fixed_stage_category_and_allowlisted_state_are_exposed(error,stage,category,state):
    result=failure_message(error,stage,enabled=True,operation='upgrade',target='002b5_attempt_execution')
    assert f'stage={stage}' in result and f'category={category}' in result and f'sqlstate={state}' in result
    assert 'operation=upgrade' in result and 'target=002b5_attempt_execution' in result
    assert SENTINEL not in result


@pytest.mark.parametrize('code',[SENTINEL,'ZZZZZ',None,{'private':SENTINEL}])
def test_unknown_or_untrusted_sqlstate_is_not_echoed(code):
    result=failure_message(database_error(code),SENTINEL,enabled=True,operation=SENTINEL,target=SENTINEL)
    assert SENTINEL not in result and 'sqlstate=not_available' in result
    assert 'stage=unclassified' in result and 'target=unclassified' in result


def test_broken_driver_diagnostic_property_cannot_break_redaction():
    class Broken(Exception):
        @property
        def pgcode(self): raise RuntimeError(SENTINEL)
    result=failure_message(sa.exc.DBAPIError(SENTINEL,{},Broken()),'migration_execution',enabled=True)
    assert 'sqlstate=not_available' in result and SENTINEL not in result


@pytest.mark.parametrize('value',[None,'','true','1','category-v1',True])
def test_diagnostics_require_exact_opt_in(value):
    assert diagnostic_mode({'ACS_MIGRATION_TEST_DIAGNOSTICS':value}) is (value=='category-v1')


def test_guarded_configuration_transfers_only_fixed_diagnostic_mode():
    assert configuration(None,{}).attributes.get('migration_diagnostic_mode') is None
    config=configuration(None,{'ACS_MIGRATION_TEST_DIAGNOSTICS':'category-v1'})
    assert config.attributes['migration_diagnostic_mode']=='category-v1'


@pytest.mark.parametrize('failure_stage',['target_guard','workflow_guard','connection_guard','command_guard','migration_execution'])
def test_real_env_boundary_classifies_synthetic_failure_without_running_migrations(monkeypatch,failure_stage):
    import migrations.safety as safety
    connection=Mock()
    config=SimpleNamespace(attributes=dict(connection=connection,migration_permit=_WORKFLOW_PERMIT,
        migration_environment={},migration_diagnostic_mode='category-v1',
        migration_diagnostic_operation='upgrade',migration_diagnostic_target='002b5_attempt_execution',
        migration_diagnostic_statement='b5.lock'))
    if failure_stage=='workflow_guard': config.attributes['migration_permit']=object()
    monkeypatch.setattr(context,'config',config,raising=False)
    def target(environment):
        if failure_stage=='target_guard': raise MigrationSafetyError(SENTINEL)
        return Mock()
    monkeypatch.setattr(safety,'target_url',target)
    def verify(connection):
        if failure_stage=='connection_guard': raise MigrationSafetyError(SENTINEL)
    monkeypatch.setattr(safety,'verify_connection',verify)
    monkeypatch.setattr(context,'is_offline_mode',lambda:False)
    monkeypatch.setattr(context,'configure',Mock())
    operation=(lambda:None)
    operation.__name__='unsupported' if failure_stage=='command_guard' else 'upgrade'
    monkeypatch.setattr(context,'get_context',lambda:SimpleNamespace(opts=dict(fn=operation,destination_rev='002b5_attempt_execution')))
    manager=Mock();manager.__enter__=Mock(return_value=None);manager.__exit__=Mock(return_value=False)
    monkeypatch.setattr(context,'begin_transaction',lambda:manager)
    def never_connect():
        from migrations.diagnostics import mark_statement
        mark_statement('b5.function.execution_guard')
        raise database_error()
    run=Mock(side_effect=never_connect)
    monkeypatch.setattr(context,'run_migrations',run)
    with pytest.raises(CommandError) as raised:
        runpy.run_path('migrations/env.py')
    rendered=''.join(traceback.format_exception(raised.value))
    assert SENTINEL not in rendered
    assert f'stage={failure_stage}' in str(raised.value)
    assert raised.value.__suppress_context__ is True
    expected='b5.function.execution_guard' if failure_stage=='migration_execution' else 'unclassified'
    assert f'statement={expected}' in str(raised.value)
    assert 'statement=b5.lock' not in str(raised.value)
    if failure_stage!='migration_execution': run.assert_not_called()


@pytest.mark.parametrize('diagnostics', ['', 'category-v1'])
@pytest.mark.parametrize('populated', [True, False])
def test_b5_workflow_distinguishes_populated_refusal_from_python_failure(
        monkeypatch, diagnostics, populated):
    from migrations import safety, workflow

    connection = Mock(spec=sa.Connection)
    connection.dialect = postgresql.dialect()
    connection.in_transaction.return_value = True
    if populated:
        connection.scalar.return_value = True
    else:
        connection.scalar.side_effect = RuntimeError(SENTINEL)
    for module in (safety, workflow):
        monkeypatch.setattr(module, 'target_url', Mock())
        monkeypatch.setattr(module, 'verify_connection', Mock())
    monkeypatch.setattr(MigrationContext, 'get_current_heads', lambda self: (EXECUTION,))

    with pytest.raises(CommandError) as raised:
        run_migration(connection, {'ACS_MIGRATION_TEST_DIAGNOSTICS': diagnostics},
                      'downgrade', target=PROCESSING)

    expected = PopulatedExecutionDowngradeRefused if populated else CommandError
    assert type(raised.value) is expected
    assert SENTINEL not in ''.join(traceback.format_exception(raised.value))
    assert raised.value.__suppress_context__ is True
    if diagnostics:
        category = 'populated_execution_downgrade' if populated else 'python_error'
        assert f'stage=migration_execution; category={category};' in str(raised.value)
    else:
        assert str(raised.value) == BASE_MESSAGE
    connection.scalar.assert_called_once()
    assert [str(call.args[0]).split()[0] for call in connection.execute.call_args_list] == [
        'SELECT', 'LOCK',
    ]
    connection.commit.assert_not_called()
    connection.rollback.assert_not_called()
