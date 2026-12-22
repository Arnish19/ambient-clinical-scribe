"""Conditional-boundary source regressions, not a PostgreSQL compiler.

PL/pgSQL reads IF/ELSIF expressions until a THEN outside parentheses/brackets.
This audit detects the specific unparenthesized CASE defect in frozen B5 bodies.
Strings/comments are ignored; it does not validate arbitrary PL/pgSQL grammar.
"""
import hashlib
import json
import re
from unittest.mock import Mock

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.database.models.v2.processing_execution import ProcessingExecution
from app.services.transcript.asr_adapter import runtime_profile
from sqlalchemy.dialects import postgresql


CONFIGURATION_KEYS = "ARRAY['beam_size','temperature','language_hint','vad_filter','compute_type']"
UNGROUPED_CONFIGURATION = "NEW.runtime_profile->'configuration'-" + CONFIGURATION_KEYS
GROUPED_CONFIGURATION = "(NEW.runtime_profile->'configuration')-" + CONFIGURATION_KEYS


def revision():
    return ScriptDirectory.from_config(Config('alembic.ini')).get_revision('002b5_attempt_execution').module


def exposed_case_conditions(sql):
    tokens=re.findall(r"'(?:''|[^'])*'|--[^\n]*|/\*.*?\*/|[A-Za-z_][A-Za-z_0-9]*|[()\[\];]",sql,re.S)
    tokens=[t.upper() for t in tokens if not t.startswith(("'",'--','/*'))]
    exposed=[]
    for i,t in enumerate(tokens):
        if t not in {'IF','ELSIF'} or (i and tokens[i-1]=='END'): continue
        depth=0
        for part in tokens[i+1:]:
            if part in {'(','['}: depth+=1
            elif part in {')',']'}: depth-=1
            elif depth==0 and part in {'THEN',';'}: break
            elif depth==0 and part=='CASE': exposed.append(i)
    return exposed


@pytest.mark.parametrize('function',range(4))
def test_b5_conditional_case_expressions_do_not_expose_branch_then(function):
    m=revision()
    assert not exposed_case_conditions((*m.VERSIONED_FUNCTIONS,m.EXECUTION_FUNCTION)[function])


@pytest.mark.parametrize('operator',['<','>'])
def test_removing_either_limit_case_group_reproduces_the_boundary_defect(operator):
    sql=revision().EXECUTION_FUNCTION
    if operator=='<':
        assert '< (CASE v_limit.key' in sql and 'ELSE 1 END) OR' in sql
        mutant=sql.replace('< (CASE v_limit.key','< CASE v_limit.key').replace('ELSE 1 END) OR','ELSE 1 END OR')
    else:
        assert '> (CASE v_limit.key' in sql and 'ELSE 0 END) THEN' in sql
        mutant=sql.replace('> (CASE v_limit.key','> CASE v_limit.key').replace('ELSE 0 END) THEN','ELSE 0 END THEN')
    assert exposed_case_conditions(mutant)


def test_boundary_audit_distinguishes_safe_case_and_ignores_quoted_keywords():
    assert exposed_case_conditions("IF amount < CASE name WHEN 'IF THEN' THEN 1 ELSE 0 END THEN RETURN NEW; END IF;")
    assert not exposed_case_conditions("IF amount < (CASE name WHEN 'IF THEN' THEN 1 ELSE 0 END) THEN RETURN NEW; END IF;")
    assert not exposed_case_conditions("IF x=1 THEN x:=CASE WHEN x=1 THEN 2 ELSE 0 END; END IF;")
    assert not exposed_case_conditions("IF x='CASE THEN' /* CASE THEN */ THEN RETURN NEW; END IF;")


def test_configuration_extraction_is_grouped_before_jsonb_subtraction():
    assert GROUPED_CONFIGURATION + "<>'{}'::jsonb" in revision().EXECUTION_FUNCTION
    assert UNGROUPED_CONFIGURATION not in revision().EXECUTION_FUNCTION


@pytest.mark.parametrize('configuration', [
    {},
    {'beam_size': 1, 'temperature': 0.5, 'language_hint': 'en',
     'vad_filter': False, 'compute_type': None},
])
def test_fixture_runtime_profile_compiles_as_nested_jsonb(configuration):
    document = runtime_profile(configuration=configuration).document()
    dialect = postgresql.dialect()
    statement = ProcessingExecution.__table__.insert().values(runtime_profile=document).compile(dialect=dialect)
    assert 'INSERT INTO public.processing_attempt_executions' in str(statement)
    assert '%(runtime_profile)s::JSONB' in str(statement)
    column = ProcessingExecution.__table__.c.runtime_profile
    payload = json.loads(column.type.dialect_impl(dialect).bind_processor(dialect)(statement.params['runtime_profile']))
    assert payload == document
    assert payload['configuration'] == configuration
    assert len(payload['limits']) == 9
    assert all(type(value) is int for value in payload['limits'].values())


def test_upgrade_sql_differs_from_original_only_in_operator_and_case_grouping(monkeypatch):
    m=revision();execute=Mock();monkeypatch.setattr(m.op,'execute',execute)
    m.upgrade()
    sql=[c.args[0] for c in execute.call_args_list]
    assert len(sql)==24 and sql[11]==m.EXECUTION_FUNCTION
    original=sql[11].replace('< (CASE v_limit.key','< CASE v_limit.key').replace('ELSE 1 END) OR','ELSE 1 END OR')\
        .replace('> (CASE v_limit.key','> CASE v_limit.key').replace('ELSE 0 END) THEN','ELSE 0 END THEN')\
        .replace(GROUPED_CONFIGURATION,UNGROUPED_CONFIGURATION)
    assert len(sql[11])-len(original)==6
    sql[11]=original
    assert hashlib.sha256(json.dumps(sql).encode()).hexdigest()==\
        '5149b885a689a2f4a3173fa287769c761666497fd75da30110ffcf818fd37f41'
