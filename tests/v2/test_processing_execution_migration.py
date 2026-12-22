"""Offline fifth-revision mapping and frozen guard contracts."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.database.models.v2.processing_execution import ProcessingExecution


def test_execution_is_scoped_digest_only_and_one_per_attempt():
    table=ProcessingExecution.__table__
    assert table.schema=='public'
    assert not set(table.c.keys())&{'text','segments','transcript','payload','lease_token','file_path'}
    assert any(isinstance(c,sa.UniqueConstraint) and tuple(c.columns.keys())==('attempt_id',) for c in table.constraints)
    fks={tuple(f.column_keys) for f in table.foreign_key_constraints}
    assert ('attempt_id','run_id','consultation_id') in fks
    assert ('source_id','consultation_id') in fks


def revision():
    return ScriptDirectory.from_config(Config('alembic.ini')).get_revision('002b5_attempt_execution').module


def test_frozen_execution_ddl_and_current_checks_match_orm_exactly():
    from app.database.models.v2.processing import ProcessingRun
    from app.database.models.v2.processing_execution import PHASE_CHECKS_V5
    m=revision();dialect=postgresql.dialect();table=ProcessingExecution.__table__
    actual=[str(sa.schema.CreateTable(table).compile(dialect=dialect))]
    actual.extend(str(sa.schema.CreateIndex(i).compile(dialect=dialect)) for i in table.indexes)
    normalize=lambda sql:'\n'.join(line.rstrip() for line in sql.strip().splitlines())
    assert {normalize(s) for s in actual}=={normalize(s) for s in m.DDL if s.startswith('CREATE')}
    for name,sql in PHASE_CHECKS_V5.items():
        assert f'ALTER TABLE public.processing_runs ADD CONSTRAINT {name} CHECK ({sql})' in m.DDL
        assert sql==str(next(c for c in ProcessingRun.__table__.constraints if c.name==name).sqltext)


def test_versioned_guards_preserve_originals_and_deferred_enforcement(monkeypatch):
    from tests.v2.test_processing_migration import declared_alias_collisions
    m=revision();statements=[]
    monkeypatch.setattr(m.op,'execute',statements.append)
    m.upgrade()
    sql='\n'.join(statements)
    for f in (*m.VERSIONED_FUNCTIONS,m.EXECUTION_FUNCTION):
        assert not declared_alias_collisions(f)
    assert sql.count('DEFERRABLE INITIALLY DEFERRED')==3
    assert 'CREATE OR REPLACE' not in sql and 'CASCADE' not in sql
    assert all(f'DROP FUNCTION public.{name}()' not in sql for name in
        ('acs_processing_run_guard','acs_processing_attempt_guard','acs_processing_consistent'))
    assert 'clock_timestamp()' in m.EXECUTION_FUNCTION and 'FOR UPDATE' in m.EXECUTION_FUNCTION
    for required in ('lease_expires_at<=v_time','hard_deadline_at<=v_time','intent_deadline_at<=v_time',
                     'Immutable execution metadata','Invalid execution start','Invalid execution limit'):
        assert required in m.EXECUTION_FUNCTION
    consistent=m.VERSIONED_FUNCTIONS[2]
    for required in ('Incomplete execution lifecycle','Executed intent cannot return to pre-execution',
                     'Invalid executed attempt history','Incomplete terminal processing history'):
        assert required in consistent


import pytest
from unittest.mock import Mock,patch


@pytest.mark.parametrize('populated',[True,False])
def test_empty_only_downgrade_preserves_v4_functions(populated):
    m=revision();bind=Mock();bind.scalar.return_value=populated
    with patch.object(m.context,'is_offline_mode',return_value=False),patch.object(m.op,'get_bind',return_value=bind), \
        patch.object(m.op,'execute') as execute,patch.object(m.op,'drop_table') as drop:
        if populated:
            with pytest.raises(RuntimeError,match='Populated'): m.downgrade()
            execute.assert_not_called();drop.assert_not_called()
        else:
            m.downgrade()
            drop.assert_called_once_with('processing_attempt_executions',schema='public')
            drops=[c.args[0] for c in execute.call_args_list if c.args[0].startswith('DROP FUNCTION')]
            assert len(drops)==4 and all('_v5()' in s for s in drops)
    assert 'ACCESS EXCLUSIVE' in str(bind.execute.call_args.args[0])
    assert 'processing_attempt_executions' in str(bind.scalar.call_args.args[0])
    assert 'terminal_code' in str(bind.scalar.call_args.args[0])


def test_offline_downgrade_refuses_before_bind():
    m=revision()
    with patch.object(m.context,'is_offline_mode',return_value=True),patch.object(m.op,'get_bind') as bind:
        with pytest.raises(RuntimeError,match='online'): m.downgrade()
        bind.assert_not_called()


def test_historical_phase_projection_is_exact_and_keeps_drift_detectable():
    from tests.revision_metadata import processing_v4_statement
    from app.database.models.v2.processing_execution import PHASE_CHECKS_V4,PHASE_CHECKS_V5
    for name,sql in PHASE_CHECKS_V5.items():
        assert processing_v4_statement(sql)==PHASE_CHECKS_V4[name]
        changed=sql.replace("phase IN (","phase NOT IN (")
        assert processing_v4_statement(changed)==changed
    assert processing_v4_statement('CREATE INDEX unexpected ON public.processing_runs(id)')==\
        'CREATE INDEX unexpected ON public.processing_runs(id)'
