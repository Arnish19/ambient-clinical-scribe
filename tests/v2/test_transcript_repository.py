"""Repository query/write contracts with synthetic reflection-free storage rows."""
from contextlib import nullcontext
from dataclasses import asdict, replace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.domain.transcript_persistence import thaw
from app.repositories.transcript_revision_repository import SQLTranscriptRepository, TranscriptIntegrityError
from tests.v2.test_transcript_persistence import bundle


def session_for(candidate):
    session = Mock()
    session.no_autoflush = nullcontext()
    session.in_transaction.return_value = True
    session.scalar.return_value = candidate.source.audio_id
    return session


def records(candidate):
    r = candidate.revision
    parent = dict(id=r.revision_id, consultation_id=r.consultation_id, kind="transcript",
        sequence=r.sequence, parent_revision_id=r.parent_revision_id, created_by=r.principal_id,
        created_at=None, origin="ai", creator_kind="service", source_transcript_id=None,
        source_soap_id=None, payload=thaw(candidate.payload), provenance=thaw(r.provenance),
        content_hash=candidate.content_hash, hash_version=candidate.hash_version)
    children = [asdict(s) | dict(revision_kind="transcript", timing_origin="asr",
                overlap=False, flags=[], quality={}) for s in candidate.segments]
    return parent, children


def test_writer_locks_scope_and_flushes_without_owning_transaction():
    candidate = bundle()
    session = session_for(candidate)
    SQLTranscriptRepository(session).append_bundle(candidate)
    statement = session.scalar.call_args.args[0]
    assert statement._for_update_arg is not None
    assert candidate.revision.consultation_id in statement.compile().params.values()
    parent_values = session.execute.call_args_list[0].args[0].compile().params
    assert parent_values["payload"] == thaw(candidate.payload)
    assert parent_values["content_hash"] == candidate.content_hash
    assert session.execute.call_args_list[1].args[1][0]["text"] == " café\n"
    session.flush.assert_called_once()
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


@pytest.mark.parametrize("stage", ["no_transaction", "wrong_audio", "invalid_hash"])
def test_invalid_writes_do_not_insert_anything(stage):
    candidate = bundle()
    session = session_for(candidate)
    if stage == "no_transaction":
        session.in_transaction.return_value = False
    elif stage == "wrong_audio":
        session.scalar.return_value = uuid4()
    else:
        candidate = replace(candidate, content_hash="b" * 64)
    with pytest.raises(ValueError):
        SQLTranscriptRepository(session).append_bundle(candidate)
    session.execute.assert_not_called()
    session.flush.assert_not_called()


@pytest.mark.parametrize("stage", ["parent", "children", "flush"])
def test_insertion_failure_propagates_to_transaction_owner(stage):
    candidate = bundle()
    session = session_for(candidate)
    error = RuntimeError("Synthetic storage failure")
    if stage == "flush":
        session.flush.side_effect = error
    else:
        session.execute.side_effect = [error] if stage == "parent" else [None, error]
    with pytest.raises(RuntimeError, match="Synthetic"):
        SQLTranscriptRepository(session).append_bundle(candidate)
    session.commit.assert_not_called()
    session.rollback.assert_not_called()  # Owner must decide whole transaction/savepoint rollback.


def test_historical_read_reconstructs_exact_hash_without_head_or_file():
    candidate = bundle()
    parent, children = records(candidate)
    session = session_for(candidate)
    parent_result = Mock()
    parent_result.mappings.return_value.one_or_none.return_value = parent
    child_result = Mock()
    child_result.mappings.return_value = children
    session.execute.side_effect = [parent_result, child_result]
    result = SQLTranscriptRepository(session).get_revision(
        candidate.revision.consultation_id, candidate.revision.revision_id)
    assert result.content_hash == candidate.content_hash
    assert result.segments == candidate.segments
    for call in session.execute.call_args_list:
        compiled = call.args[0].compile(dialect=postgresql.dialect())
        sql = str(compiled)
        assert "consultation_id" in sql and "transcript_storage" in compiled.params.values()
        assert "transcript_head_id" not in sql
    session.commit.assert_not_called()


@pytest.mark.parametrize("change", ["hash", "count", "order", "flags", "scope", "origin"])
def test_read_integrity_failures_are_safe_and_never_repaired(change):
    candidate = bundle()
    parent, children = records(candidate)
    if change == "hash":
        parent["content_hash"] = "b" * 64
    elif change == "count":
        children.pop()
    elif change == "order":
        children.reverse()
    elif change == "flags":
        children[0]["flags"] = ["untrusted"]
    elif change == "scope":
        children[0]["consultation_id"] = uuid4()
    else:
        parent["origin"] = "human"
    session = session_for(candidate)
    first = Mock()
    first.mappings.return_value.one_or_none.return_value = parent
    second = Mock()
    second.mappings.return_value = children
    session.execute.side_effect = [first, second]
    with pytest.raises(TranscriptIntegrityError, match="^Transcript integrity check failed.$"):
        SQLTranscriptRepository(session).get_revision(candidate.revision.consultation_id, candidate.revision.revision_id)
    session.flush.assert_not_called()


def test_missing_parent_and_page_contracts():
    candidate = bundle()
    session = session_for(candidate)
    session.execute.return_value.mappings.return_value.one_or_none.return_value = None
    repo = SQLTranscriptRepository(session)
    assert repo.get_revision(candidate.revision.consultation_id, uuid4()) is None
    session.execute.return_value.mappings.return_value = []
    assert repo.list_segments(candidate.revision.consultation_id, candidate.revision.revision_id,
                              after_ordinal=0, limit=12) == ()
    stmt = session.execute.call_args.args[0]
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "ORDER BY public.transcript_segments.ordinal" in sql
    assert "revision_kind = public.artifact_revisions.kind" in sql
    assert 12 in stmt.compile().params.values()
    for kwargs in ({"limit": 0}, {"limit": 501}, {"limit": True}, {"after_ordinal": -1}):
        with pytest.raises(ValueError):
            repo.list_segments(candidate.revision.consultation_id, candidate.revision.revision_id, **kwargs)
