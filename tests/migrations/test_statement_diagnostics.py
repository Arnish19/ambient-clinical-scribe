"""Synthetic failures only: locate B5 statements without executing database SQL."""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alembic import context
from alembic.config import Config
from alembic.script import ScriptDirectory

from migrations.diagnostics import failure_message,mark_statement

IDS=(
    'b5.lock', 'b5.table.create', 'b5.index.attempt_scope', 'b5.index.source_scope',
    'b5.check.state.drop', 'b5.check.state.add', 'b5.check.phase.drop', 'b5.check.phase.add',
    'b5.function.run_guard', 'b5.function.attempt_guard', 'b5.function.consistent',
    'b5.function.execution_guard',
    'b5.rebind.run_guard.drop', 'b5.rebind.run_guard.create',
    'b5.rebind.attempt_guard.drop', 'b5.rebind.attempt_guard.create',
    'b5.rebind.run_consistent.drop', 'b5.rebind.run_consistent.create',
    'b5.rebind.attempt_consistent.drop', 'b5.rebind.attempt_consistent.create',
    'b5.trigger.execution_guard', 'b5.trigger.execution_consistent',
    'b5.trigger.execution_delete', 'b5.trigger.execution_truncate',
)


def revision():
    return ScriptDirectory.from_config(Config('alembic.ini')).get_revision('002b5_attempt_execution').module


@pytest.mark.parametrize('index',range(24))
def test_each_failed_statement_keeps_only_its_predefined_identifier(monkeypatch,index):
    m=revision();config=SimpleNamespace(attributes={'migration_diagnostic_mode':'category-v1'})
    monkeypatch.setattr(context,'config',config,raising=False)
    count=0
    error=RuntimeError('SYNTHETIC_PRIVATE_EXCEPTION')
    def execute(statement):
        nonlocal count
        current=count;count+=1
        if current==index: raise error
    monkeypatch.setattr(m.op,'execute',execute)
    with pytest.raises(RuntimeError) as raised: m.upgrade()
    assert raised.value is error
    assert config.attributes['migration_diagnostic_statement']==IDS[index]
    result=failure_message(error,'migration_execution',enabled=True,
        statement=config.attributes['migration_diagnostic_statement'])
    assert f'statement={IDS[index]}' in result and 'SYNTHETIC_PRIVATE_EXCEPTION' not in result
    assert count==index+1  # No later SQL, retry or cleanup after a failed statement.


def test_successful_upgrade_sql_matches_corrected_snapshot_and_marker_is_cleared(monkeypatch):
    m=revision();config=SimpleNamespace(attributes={'migration_diagnostic_mode':'category-v1'})
    monkeypatch.setattr(context,'config',config,raising=False)
    execute=Mock();monkeypatch.setattr(m.op,'execute',execute)
    m.upgrade()
    sql=[c.args[0] for c in execute.call_args_list]
    assert len(sql)==24
    assert hashlib.sha256(json.dumps(sql).encode()).hexdigest()==\
        'ed84dd62991b33062ec891ed85b2f6533f88c14c465a81936688e0a862b3c5bf'
    assert config.attributes.get('migration_diagnostic_statement') is None


@pytest.mark.parametrize('identifier',['PRIVATE_LOCATOR',{},None,'b5.function.execution_guard'])
def test_only_allowlisted_statement_identifiers_are_rendered(identifier):
    result=failure_message(RuntimeError('PRIVATE_VALUE'),'migration_execution',enabled=True,statement=identifier)
    expected='b5.function.execution_guard' if identifier=='b5.function.execution_guard' else 'unclassified'
    assert f'statement={expected}' in result and 'PRIVATE' not in result


def test_markers_require_opt_in_and_do_not_touch_other_configuration(monkeypatch):
    config=SimpleNamespace(attributes={'untouched':True})
    monkeypatch.setattr(context,'config',config,raising=False)
    mark_statement('b5.lock')
    assert config.attributes=={'untouched':True}
    config.attributes['migration_diagnostic_mode']='category-v1'
    mark_statement('b5.lock')
    assert config.attributes['migration_diagnostic_statement']=='b5.lock'
    mark_statement('PRIVATE_VALUE')
    assert config.attributes['migration_diagnostic_statement'] is None
