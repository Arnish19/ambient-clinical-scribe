"""Frozen fourth-revision DDL and safety gates; no connections."""
from unittest.mock import Mock, patch
import hashlib
import re

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.database.models.v2.processing import PROCESSING_TABLES
from app.database.models.v2.shared import AuditEvent, V2Base
from migrations.preflight import PROCESSING, TRANSCRIPT, verify_revision
from migrations.safety import MigrationSafetyError
from migrations import workflow
from tests.migrations.test_connection_contract import environment


def revision():
    return ScriptDirectory.from_config(Config("alembic.ini")).get_revision(PROCESSING).module


def test_exact_graph_and_all_frozen_processing_ddl_including_prospective_index():
    verify_revision()
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    assert scripts.get_heads() == ['0030_review_icd_items']
    assert [(r.revision, r.down_revision) for r in scripts.walk_revisions()] == [
        ("0030_review_icd_items", "002b5_attempt_execution"),
        ('002b5_attempt_execution',PROCESSING), (PROCESSING, TRANSCRIPT), (TRANSCRIPT, '002b1_shared_foundation'),
        ('002b1_shared_foundation', '002b0_v1_baseline'), ('002b0_v1_baseline', None)]
    d = postgresql.dialect()
    expected = []
    for name in PROCESSING_TABLES:
        table = V2Base.metadata.tables['public.' + name]
        expected.append(str(sa.schema.CreateTable(table).compile(dialect=d)))
        expected.extend(str(sa.schema.CreateIndex(i).compile(dialect=d)) for i in table.indexes)
        expected.extend(str(sa.schema.AddConstraint(f).compile(dialect=d)) for f in table.foreign_key_constraints if f.use_alter)
    expected.extend(str(sa.schema.CreateIndex(i).compile(dialect=d)) for i in AuditEvent.__table__.indexes
                    if i.name == 'uq_processing_cleanup')
    from tests.revision_metadata import processing_v4_statement
    normalized = lambda sql: '\n'.join(line.rstrip() for line in processing_v4_statement(sql).strip().splitlines())
    assert {normalized(x) for x in expected} == {normalized(x) for x in revision().DDL}
    cleanup = [s for s in revision().DDL if 'CREATE UNIQUE INDEX uq_processing_cleanup' in s]
    assert len(cleanup) == 1 and "WHERE action = 'processing.attempt.cleanup_confirmed'" in cleanup[0]


@pytest.mark.parametrize('populated', [False, True])
def test_processing_downgrade_refuses_any_retained_history_before_drop(populated):
    m, bind = revision(), Mock()
    bind.scalar.return_value = populated
    with patch.object(m.context, 'is_offline_mode', return_value=False), patch.object(m.op, 'get_bind', return_value=bind), \
            patch.object(m.op, 'execute') as execute, patch.object(m.op, 'drop_table') as drop:
        if populated:
            with pytest.raises(RuntimeError, match='Populated'):
                m.downgrade()
            execute.assert_not_called()
            drop.assert_not_called()
        else:
            m.downgrade()
            assert [c.args[0] for c in drop.call_args_list] == list(reversed(PROCESSING_TABLES))
    assert 'ACCESS EXCLUSIVE' in str(bind.execute.call_args.args[0])
    assert all(name in str(bind.scalar.call_args.args[0]) for name in (*PROCESSING_TABLES, 'audit_events'))


def test_offline_downgrade_does_not_read_database():
    m = revision()
    with patch.object(m.context, 'is_offline_mode', return_value=True), patch.object(m.op, 'get_bind') as bind:
        with pytest.raises(RuntimeError, match='online'):
            m.downgrade()
        bind.assert_not_called()


@pytest.mark.parametrize('operation,target', [('upgrade','head'), ('upgrade','heads'),
    ('stamp',PROCESSING), ('downgrade','head')])
def test_new_revision_does_not_enable_alias_or_stamp(operation,target):
    with patch.object(workflow, 'verify_connection') as verify:
        with pytest.raises(MigrationSafetyError):
            workflow.run_migration(Mock(), environment(), operation, target=target)
        verify.assert_not_called()


def test_additive_guard_structure_and_frozen_history():
    m = revision()
    sql = '\n'.join(m.DDL + m.FUNCTIONS + m.TRIGGERS)
    assert sql.count('CREATE TABLE') == 3
    for forbidden in ('CREATE OR REPLACE', 'CASCADE', 'CREATE TYPE', 'ALTER TABLE public.audio_files',
                      'succeeded', 'variable_conflict'):
        assert forbidden not in sql
    assert sql.count('DEFERRABLE INITIALLY DEFERRED') == 2
    assert 'clock_timestamp()' in sql and 'FOR UPDATE' in sql
    assert 'lease_expires_at<=t' in sql and 'Incomplete terminal processing history' in sql
    assert 'BEFORE TRUNCATE' in sql and 'Reserved processing lifecycle history exists' in m.PREFLIGHT


def declared_alias_collisions(sql):
    """Check the simple, unquoted declaration/alias syntax in these frozen funcs.

    This is a source regression check, not a PostgreSQL compiler/emulator.
    A row variable and table alias with the same name make alias.field ambiguous.
    """
    declarations = re.search(r'\bDECLARE\s+(.*?)\bBEGIN\b', sql, re.S).group(1)
    variables = set(re.findall(r'(?:^|;)\s*([a-z_]\w*)\s+', declarations))
    aliases = set(re.findall(
        r'\b(?:FROM|JOIN)\s+public\.\w+\s+(?:AS\s+)?([a-z_]\w*)\s+(?=WHERE\b|ON\b)', sql))
    return variables & aliases


@pytest.mark.parametrize('function', range(6))
def test_processing_function_variables_do_not_shadow_sql_aliases(function):
    assert not declared_alias_collisions(revision().FUNCTIONS[function])


def test_alias_audit_detects_the_reported_ambiguous_row_reference():
    original_pattern = '''CREATE FUNCTION example() RETURNS trigger AS $$
      DECLARE a public.processing_attempts%ROWTYPE; rid uuid;
      BEGIN
        IF EXISTS (SELECT 1 FROM public.processing_attempts a WHERE a.run_id=rid) THEN
          RETURN NEW;
        END IF;
      END $$ LANGUAGE plpgsql'''
    assert declared_alias_collisions(original_pattern) == {'a'}
    assert not declared_alias_collisions(original_pattern.replace('DECLARE a ', 'DECLARE v_attempt '))


def test_consistency_logic_unchanged_apart_from_variable_and_column_qualification():
    sql = next(f for f in revision().FUNCTIONS if 'FUNCTION public.acs_processing_consistent()' in f)
    sql = re.sub(r'\bv_attempt\b', 'a', sql)
    for alias in ('pr', 'pa', 'mr', 'ev'):
        sql = re.sub(r'\b' + alias + r'\.', '', sql)
        sql = re.sub(r'\s+AS ' + alias + r'\b', '', sql)
    normalized = re.sub(r'\s+', ' ', sql).strip()
    assert hashlib.sha256(normalized.encode()).hexdigest() == '293fdd5cd1e1b25e9c69af5c624163956915570ee041d398bfa0ef2964082e39'
