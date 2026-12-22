import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.support import SafetyError, disposable_database_url, safe_test_engine, verify_database


@pytest.fixture
def postgres_session(v1, request):
    if not request.config.getoption("--run-database"):
        pytest.skip("Disposable PostgreSQL is opt-in")
    try:
        url = disposable_database_url(os.environ)
        engine = safe_test_engine(os.environ)
    except SafetyError as error:
        pytest.fail(str(error), pytrace=False)
    connection = None
    transaction = None
    session = None
    try:
        connection = engine.connect()
        transaction = connection.begin()
        verify_database(connection, url.database)
        schema = "acs_test_" + uuid4().hex
        # Fresh namespace only. DDL and repository commits stay inside this outer
        # transaction; teardown rolls it back, never drops an existing schema/DB.
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        if connection.scalar(text("SELECT current_schema()")) != schema:
            raise SafetyError("Test schema isolation was not established.")
        v1.base.Base.metadata.create_all(connection)  # Ephemeral V1 test DDL only.
        session = Session(bind=connection, join_transaction_mode="create_savepoint",
                          expire_on_commit=False)
        yield session
    except SafetyError as error:
        pytest.fail(str(error), pytrace=False)
    finally:
        if session is not None:
            session.close()
        if transaction is not None and transaction.is_active:
            transaction.rollback()
        if connection is not None:
            connection.close()
        engine.dispose()
