"""Offline SQL generation and guarded isolated online execution only."""
import os

from alembic import context
from alembic.util import CommandError
import sqlalchemy as sa
from migrations.safety import (MigrationSafetyError, _WORKFLOW_PERMIT, target_url,
                               verify_connection)
from migrations.diagnostics import (MODE, PopulatedExecutionDowngrade,
                                    PopulatedExecutionDowngradeRefused, failure_message)
from migrations.preflight import EXECUTION, REVIEW


def registered_metadata():
    from app.database import models  # noqa: F401 -- registers actual V1 tables
    from app.database.base import Base
    from app.database.models.v2.shared import SHARED_TABLES, V2Base
    from app.database.models.v2.transcript import TRANSCRIPT_TABLES
    from app.database.models.v2.processing import PROCESSING_TABLES
    from app.database.models.v2.processing_execution import EXECUTION_TABLES
    from app.database.models.v2.review import ICDRevisionItem

    metadata = sa.MetaData(schema="public")
    for table in Base.metadata.sorted_tables:
        table.to_metadata(metadata, schema="public", referred_schema_fn=lambda *args: "public")
    for name in (*SHARED_TABLES, *TRANSCRIPT_TABLES, *PROCESSING_TABLES, *EXECUTION_TABLES):
        V2Base.metadata.tables["public." + name].to_metadata(metadata)
    ICDRevisionItem.__table__.to_metadata(metadata)
    return metadata


def run():
    stage = 'environment_setup'
    diagnostic = False
    diagnostic_operation = diagnostic_target = None
    config = None
    try:
        config = context.config
        config.attributes.pop('migration_diagnostic_statement', None)
        diagnostic = config.attributes.get('migration_diagnostic_mode') == MODE
        diagnostic_operation = config.attributes.get('migration_diagnostic_operation')
        diagnostic_target = config.attributes.get('migration_diagnostic_target')
        environment = config.attributes.get("migration_environment", os.environ)
        stage = 'target_guard'
        url = target_url(environment)
        stage = 'metadata_registration'
        metadata = registered_metadata()
        if context.is_offline_mode():
            stage = 'context_configuration'
            context.configure(url=url, target_metadata=metadata, literal_binds=True,
                              include_schemas=True, version_table_schema="public")
            if context.get_context().opts["fn"].__name__ == "do_stamp":
                raise MigrationSafetyError("Offline stamping is not permitted.")
            stage = 'offline_execution'
            with context.begin_transaction():
                context.run_migrations()
            return
        connection = config.attributes.get("connection")
        stage = 'workflow_guard'
        if config.attributes.get("migration_permit") is not _WORKFLOW_PERMIT or connection is None:
            raise MigrationSafetyError("Use the guarded workflow or migration test harness.")
        stage = 'connection_guard'
        verify_connection(connection)
        stage = 'context_configuration'
        context.configure(connection=connection, target_metadata=metadata,
                          include_schemas=True, version_table_schema="public",
                          compare_type=True, compare_server_default=True)
        # Alembic 1.18.5 normalizes a one-element stamp target to a string in
        # get_revision_argument(). Inspect original command options instead.
        stage = 'command_guard'
        options = context.get_context().opts
        operation = options["fn"].__name__
        if operation == "do_stamp":
            if (config.attributes.get("adoption_permit") is not _WORKFLOW_PERMIT
                    or options["destination_rev"] != ("002b0_v1_baseline",)
                    or options.get("purge")):
                raise MigrationSafetyError("Only checked exact-baseline adoption is permitted.")
        elif (operation, options.get("destination_rev")) not in {
            ("upgrade", "002b0_v1_baseline"), ("upgrade", "002b1_shared_foundation"),
            ("upgrade", "002b2_transcript_segments"), ("downgrade", "002b1_shared_foundation"),
            ("upgrade", "002b4_processing_intent"), ("downgrade", "002b2_transcript_segments"),
            ("upgrade", "002b5_attempt_execution"), ("downgrade", "002b4_processing_intent"),
            ("upgrade", REVIEW), ("downgrade", EXECUTION),
            ("downgrade", "base"), ("downgrade", "002b0_v1_baseline"),
        }:
            raise MigrationSafetyError("Unsupported online migration command.")
        destination = options.get("destination_rev")
        if destination == REVIEW or operation == "downgrade":
            heads = context.get_context().get_current_heads()
            if ((destination == REVIEW and heads != (EXECUTION,))
                    or (operation == "downgrade"
                        and (destination == EXECUTION or REVIEW in heads)
                        and (heads != (REVIEW,) or destination != EXECUTION))):
                raise MigrationSafetyError("Review migration requires the exact adjacent revision.")
        stage = 'migration_execution'
        with context.begin_transaction():
            context.run_migrations()
    except Exception as error:
        # DBAPI errors can embed credentials, SQL parameters and server details.
        error_type = (PopulatedExecutionDowngradeRefused
                      if isinstance(error, PopulatedExecutionDowngrade) else CommandError)
        raise error_type(failure_message(error, stage, enabled=diagnostic,
            operation=diagnostic_operation, target=diagnostic_target,
            statement=(config.attributes.get('migration_diagnostic_statement')
                       if config is not None and stage == 'migration_execution' else None))) from None


run()
