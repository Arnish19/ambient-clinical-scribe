from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.domain import revisions
from app.repositories.shared_repository import SQLSharedRepository
from tests.v2.test_shared import content


def test_canonical_policy_is_stored_and_part_of_hash_input():
    from app.database.models.v2.shared import ArtifactRevision
    assert ArtifactRevision.__table__.c.hash_version.server_default.arg == revisions.CONTENT_HASH_VERSION
    assert b'"hash_version":"acs-content-v1"' in revisions.canonical_bytes(content())
    assert revisions.canonical_bytes(content(hash_version=revisions.CONTENT_HASH_VERSION)) == revisions.canonical_bytes(content())
    with pytest.raises(ValueError):
        revisions.canonical_bytes(content(), version="unreviewed")


def test_scoped_receipt_replay_or_payload_conflict():
    digest = "a" * 64
    assert revisions.receipt_replay(None, digest) is False
    assert revisions.receipt_replay(digest, digest) is True
    with pytest.raises(revisions.IdempotencyConflict):
        revisions.receipt_replay(digest, "b" * 64)
    for invalid in ("", "not-a-hash", None):
        with pytest.raises(ValueError):
            revisions.receipt_replay(digest, invalid)


def test_revision_lookup_is_consultation_scoped():
    session = MagicMock()
    consultation, revision = uuid4(), uuid4()
    SQLSharedRepository(session).revision(consultation, revision)
    statement = session.scalar.call_args.args[0].compile(dialect=postgresql.dialect())
    assert {consultation, revision} <= set(statement.params.values())
    assert "consultation_id =" in str(statement)
    session.get.assert_not_called()


@pytest.mark.parametrize("active", ["false", 1, [], None])
def test_authorship_requires_actual_active_boolean(active):
    with pytest.raises(ValueError):
        revisions.validate_authorship("human", "human", active=active, mode="clinical")


@pytest.mark.parametrize("regenerate", ["false", 1, None])
def test_regeneration_flag_requires_boolean(regenerate):
    with pytest.raises(ValueError, match="boolean"):
        revisions.decide_save(1, 1, "same", "same", regenerate=regenerate)


def test_malformed_lineage_reference_has_safe_domain_error():
    with pytest.raises(ValueError, match="lineage"):
        revisions.validate_lineage(uuid4(), "transcript", 2, parent={"id": "untrusted"})


def test_frozen_trigger_guards_cover_insert_and_upstream_existence():
    from tests.v2.test_shared_migration import revision
    module = revision()
    functions = "\n".join(module.FUNCTIONS)
    assert "IF TG_OP = 'INSERT'" in functions
    assert "NEW.version <> 1" in functions
    assert "Transcript source must already exist" in functions
    assert "SOAP source must already exist" in functions
