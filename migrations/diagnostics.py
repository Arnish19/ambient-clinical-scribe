"""Opt-in, fixed-vocabulary diagnostics; never render exception/SQL/target data."""
from alembic.util import CommandError
from sqlalchemy.exc import DBAPIError,SQLAlchemyError

from migrations.safety import MigrationSafetyError


class PopulatedExecutionDowngrade(RuntimeError):
    """B5 found retained execution state before applying downgrade DDL."""


class PopulatedExecutionDowngradeRefused(CommandError):
    """Sanitized workflow result for B5's populated-storage guard."""


BASE_MESSAGE='Migration refused or failed; target details suppressed.'
MODE='category-v1'
STAGES=frozenset({'environment_setup','target_guard','metadata_registration',
    'workflow_guard','connection_guard','context_configuration','command_guard',
    'migration_execution','offline_execution'})
TARGETS=frozenset({'base','002b0_v1_baseline','002b1_shared_foundation',
    '002b2_transcript_segments','002b4_processing_intent','002b5_attempt_execution',
    '0030_review_icd_items'})
# Only exact, reviewed server status codes may be exposed. No driver messages,
# diagnostic object names, hints, contexts, SQL, parameters or connection strings.
SQLSTATES=frozenset({'42601','42702','42703','42883','42P01','42704','42710',
    '42P07','42830','42804','42809','23502','23503','23505','23514','42501',
    '55P03','40P01','55006','57014','08000','08003','08006','08001'})
STATEMENTS=frozenset({
    'b5.lock','b5.table.create','b5.index.attempt_scope','b5.index.source_scope',
    'b5.check.state.drop','b5.check.state.add','b5.check.phase.drop','b5.check.phase.add',
    'b5.function.run_guard','b5.function.attempt_guard','b5.function.consistent',
    'b5.function.execution_guard',
    'b5.rebind.run_guard.drop','b5.rebind.run_guard.create',
    'b5.rebind.attempt_guard.drop','b5.rebind.attempt_guard.create',
    'b5.rebind.run_consistent.drop','b5.rebind.run_consistent.create',
    'b5.rebind.attempt_consistent.drop','b5.rebind.attempt_consistent.create',
    'b5.trigger.execution_guard','b5.trigger.execution_consistent',
    'b5.trigger.execution_delete','b5.trigger.execution_truncate',
})


def diagnostic_mode(environment):
    return environment.get('ACS_MIGRATION_TEST_DIAGNOSTICS')==MODE


def mark_statement(identifier):
    """In-memory marker only; no logging, query, exception handling or authority."""
    from alembic import context
    config=getattr(context,'config',None)
    if config is not None and config.attributes.get('migration_diagnostic_mode')==MODE:
        config.attributes['migration_diagnostic_statement']=(identifier
            if type(identifier) is str and identifier in STATEMENTS else None)


def failure_message(error,stage,*,enabled=False,operation=None,target=None,statement=None):
    if not enabled: return BASE_MESSAGE
    category='python_error'
    state='not_available'
    if isinstance(error,PopulatedExecutionDowngrade): category='populated_execution_downgrade'
    elif isinstance(error,MigrationSafetyError): category='guard_rejected'
    elif isinstance(error,DBAPIError):
        category='database_error'
        try:
            code=getattr(error.orig,'pgcode',None)
            if type(code) is str and code in SQLSTATES: state=code
        except Exception:
            pass  # Failure to read diagnostics never enables raw exception text.
    elif isinstance(error,SQLAlchemyError): category='sqlalchemy_error'
    stage=stage if type(stage) is str and stage in STAGES else 'unclassified'
    operation=operation if type(operation) is str and operation in {'upgrade','downgrade','stamp'} else 'unclassified'
    target=target if type(target) is str and target in TARGETS else 'unclassified'
    statement=statement if type(statement) is str and statement in STATEMENTS else 'unclassified'
    return (f'{BASE_MESSAGE} [diagnostic={MODE}; stage={stage}; category={category}; '
        f'sqlstate={state}; operation={operation}; target={target}; statement={statement}]')
