"""Historical schema projections; never normalize away drift at the current head."""
import sqlalchemy as sa


def processing_v4_statement(statement):
    """Project exactly the two expanded phase checks for the historical B4 target.

    All other checks/columns/indexes still compare verbatim. The new migration
    tests independently require the exact full current phase constraints.
    """
    from app.database.models.v2.processing_execution import PHASE_CHECKS_V4,PHASE_CHECKS_V5
    for name,sql in PHASE_CHECKS_V5.items():
        statement=statement.replace(sql,PHASE_CHECKS_V4[name])
    return statement


def before_execution(metadata):
    """Exact B4 phase checks on a copy for tests targeting revision four."""
    from app.database.models.v2.processing_execution import PHASE_CHECKS_V4
    result=sa.MetaData(schema=metadata.schema)
    for table in metadata.tables.values(): table.to_metadata(result)
    runs=result.tables['public.processing_runs']
    for constraint in runs.constraints:
        if constraint.name in PHASE_CHECKS_V4:
            constraint.sqltext=sa.text(PHASE_CHECKS_V4[constraint.name])
    return result


def before_processing(metadata):
    """002B-1/2 snapshots predate exactly this prospective audit index.

    Return a copy: metadata normalization and drift comparison remain unchanged.
    Processing schema tests independently require this index in current metadata
    and the frozen fourth migration.
    """
    result = sa.MetaData(schema=metadata.schema)
    for table in metadata.tables.values():
        table.to_metadata(result)
    audit = result.tables["public.audit_events"]
    for index in tuple(audit.indexes):
        if index.name == "uq_processing_cleanup":
            audit.indexes.remove(index)
    return result
