from dataclasses import replace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.domain.revisions import (RevisionRef, VersionConflict, canonical_bytes,
    content_hash, decide_save, validate_authorship, validate_lineage)
from app.database.models.v2.shared import ArtifactRevision
from app.repositories.shared_repository import SQLSharedRepository
from tests.v2.test_shared import content


def test_transcript_soap_icd_and_parent_lineage():
    cid = uuid4()
    transcript = RevisionRef(uuid4(), cid, "transcript", 1)
    soap = RevisionRef(uuid4(), cid, "soap", 1, transcript.id)
    validate_lineage(cid, "transcript", 1)
    validate_lineage(cid, "transcript", 2, parent=transcript)
    validate_lineage(cid, "soap", 1, source_transcript=transcript)
    validate_lineage(cid, "icd", 1, source_transcript=transcript, source_soap=soap)
    for wrong in (replace(transcript, id="invalid"), replace(transcript, consultation_id=uuid4()),
                  replace(transcript, kind="soap"), replace(transcript, sequence=0)):
        with pytest.raises(ValueError):
            validate_lineage(cid, "soap", 1, source_transcript=wrong)
    with pytest.raises(ValueError):
        validate_lineage(cid, "transcript", 1, parent=transcript)
    with pytest.raises(ValueError):
        validate_lineage(cid, "icd", 1, source_transcript=transcript,
                         source_soap=replace(soap, source_transcript_id=uuid4()))


@pytest.mark.parametrize("kind,sources", [
    ("transcript", "transcript"), ("transcript", "soap"), ("soap", "none"),
    ("icd", "none"), ("icd", "transcript"), ("invalid", "none"),
])
def test_invalid_source_shapes(kind, sources):
    cid = uuid4()
    kwargs = {} if sources == "none" else {"source_" + sources: RevisionRef(uuid4(), cid, sources, 1)}
    with pytest.raises(ValueError):
        validate_lineage(cid, kind, 1, **kwargs)


@pytest.mark.parametrize("origin,actor,mode", [
    ("ai", "service", "clinical"), ("human", "human", "clinical"),
    ("human", "demo", "demo"), ("legacy_import", "service", "clinical"),
])
def test_valid_authorship(origin, actor, mode):
    validate_authorship(origin, actor, active=True, mode=mode)


@pytest.mark.parametrize("origin,actor,active,mode", [
    ("ai", "human", True, "clinical"), ("human", "service", True, "clinical"),
    ("human", "demo", True, "clinical"), ("ai", "service", False, "demo"),
    ("approved", "human", True, "clinical"), ("human", "human", True, "invalid"),
])
def test_invalid_authorship(origin, actor, active, mode):
    with pytest.raises(ValueError):
        validate_authorship(origin, actor, active=active, mode=mode)


@pytest.mark.parametrize("changes", [
    {"unexpected_clinical_field": "must not disappear"}, {"payload": {1: "not a string key"}},
    {"payload": {"invalid": float("nan")}}, {"source_soap_id": "invalid"},
    {"segments": [{"start_ms": 0, "end_ms": 0}]},
    {"segments": [{"start_ms": None, "end_ms": 2}]},
    {"segments": [{"start_ms": True, "end_ms": 2}]},
    {"segments": [{"speaker_labels": ["unknown"]}]},
    {"segments": [{"speaker_keys": ["client-key"]}]},
    {"speakers": [{"label": "same"}, {"label": "same"}]},
])
def test_malformed_canonical_content_refused(changes):
    with pytest.raises((ValueError, TypeError)):
        canonical_bytes(content(**changes))


def test_source_uuid_normalization_and_semantic_order():
    source = uuid4()
    assert content_hash(content(source_transcript_id=source)) == content_hash(content(source_transcript_id=str(source)))
    assert content_hash(content(segments=[{"text": "a"}, {"text": "b"}])) != content_hash(content(segments=[{"text": "b"}, {"text": "a"}]))
    assert content_hash(content(speakers=[{"label": "a", "role": "unknown"}])) != content_hash(content(speakers=[{"label": "a", "role": "patient"}]))
    assert content_hash(content(audio_identity={"sha256": "a"*64})) != content_hash(content(audio_identity={"sha256": "b"*64}))


@pytest.mark.parametrize("current,expected", [(True, 1), (1, False), (0, 0), (-1, 1)])
def test_invalid_versions(current, expected):
    with pytest.raises(ValueError):
        decide_save(current, expected, "same", "same")


def test_repository_head_compare_and_swap_and_transaction_ownership():
    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = 4
    repository = SQLSharedRepository(session)
    assert repository.advance_head(uuid4(), "transcript", uuid4(), 3) == 4
    statement = session.execute.call_args.args[0]
    compiled = str(statement.compile(dialect=postgresql.dialect()))
    assert "version =" in compiled and "RETURNING" in compiled
    assert "version +" in compiled
    session.execute.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(VersionConflict):
        repository.advance_head(uuid4(), "transcript", uuid4(), 3)
    repository.append(ArtifactRevision())
    session.flush.assert_called_once()
    session.commit.assert_not_called()
    session.rollback.assert_not_called()
    repository.consultation(uuid4(), lock=True)
    assert "FOR UPDATE" in str(session.scalar.call_args.args[0].compile(dialect=postgresql.dialect()))
