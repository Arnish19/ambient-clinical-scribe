from uuid import uuid4

import pytest

from app.domain.revisions import canonical_bytes, content_hash, decide_save, VersionConflict


def content(**changes):
    return {"kind": "transcript", "payload": {"language": "en", "timing_status": "unavailable"},
            "audio_identity": None, "segments": [], "speakers": [], "items": [], **changes}


def test_hash_is_canonical_and_ignores_envelope_metadata():
    first = content(payload={"b": 1, "a": " exact \n"}, id=str(uuid4()), created_by=str(uuid4()))
    second = content(payload={"a": " exact \n", "b": 1}, id=str(uuid4()), created_by=str(uuid4()))
    assert canonical_bytes(first) == canonical_bytes(second)
    assert content_hash(first) == content_hash(second)
    assert content_hash(first) != content_hash(content(payload={"a": "exact", "b": 1}))


def test_child_ids_do_not_define_content_and_speaker_order_is_canonical():
    a = content(segments=[{"id": "old", "client_key": "a", "text": "x", "start_ms": 0, "end_ms": 1}],
                speakers=[{"id": "old", "label": "b", "role": "unknown"}, {"label": "a", "role": "other"}])
    b = content(segments=[{"id": "new", "client_key": "b", "text": "x", "start_ms": 0, "end_ms": 1}],
                speakers=[{"label": "a", "role": "other"}, {"id": "new", "label": "b", "role": "unknown"}])
    assert content_hash(a) == content_hash(b)
    b["segments"][0]["end_ms"] = 2
    assert content_hash(a) != content_hash(b)


def test_sources_are_part_of_hash():
    assert content_hash(content()) != content_hash(content(source_transcript_id=str(uuid4())))


@pytest.mark.parametrize("regenerate,expected", [(False, (False, 3)), (True, (True, 4))])
def test_equal_content_noop_and_regeneration(regenerate, expected):
    assert decide_save(3, 3, "same", "same", regenerate=regenerate) == expected


def test_conflict_is_checked_even_for_equal_content():
    with pytest.raises(VersionConflict):
        decide_save(3, 2, "same", "same")


def test_mapping_is_opt_in_and_lineage_constraints_are_typed():
    from app.database.base import Base
    from app.database.models.v2.shared import V2Base, SHARED_TABLES
    assert set(Base.metadata.tables) == {"audio_files", "transcripts", "soap_notes"}
    assert len(SHARED_TABLES) == 7
    table = V2Base.metadata.tables["public.artifact_revisions"]
    assert {"fk_revision_parent", "fk_revision_transcript", "fk_revision_soap", "fk_revision_soap_lineage"} <= {
        fk.name for fk in table.foreign_key_constraints}
