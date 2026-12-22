"""Comparison metadata for the guarded public-search-path PostgreSQL harness."""
import sqlalchemy as sa


def default_schema_metadata(metadata):
    """Represent public as the default schema without changing live mappings.

    Alembic reflects default-schema tables and FK targets with schema=None.
    Its FK signatures do not normalize explicit public qualifiers themselves.
    The migration harness verifies search_path=public before this is used.
    """
    result = sa.MetaData()
    for table in metadata.tables.values():
        copied = table.to_metadata(
            result, schema=None if table.schema == "public" else table.schema,
            referred_schema_fn=lambda table, schema, constraint, referred_schema:
                sa.schema.BLANK_SCHEMA if referred_schema == "public" else referred_schema,
        )
        # to_metadata regenerates Column(index=True) indexes, deriving their
        # names from the copied table's now-unqualified column labels. Restore
        # only those names; explicit indexes are already copied verbatim.
        generated_names = {
            tuple(index.columns.keys()): index.name
            for index in table.indexes if index._column_flag
        }
        for index in copied.indexes:
            if index._column_flag:
                index.name = generated_names[tuple(index.columns.keys())]
    return result
