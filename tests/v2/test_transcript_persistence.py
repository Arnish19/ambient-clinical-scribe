"""Offline contracts; no database or provider execution."""
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from app.database.models.v2.transcript import TranscriptSegmentRow
from app.domain.transcript_persistence import (
    MachineRevisionContext, VerifiedAudioEvidence, build_machine_bundle,
    canonical_document, validate_bundle,
)
from app.domain.revisions import canonical_bytes, content_hash
from app.schemas.transcript_segments import TimestampedTranscript, TranscriptSegment


def context(**changes):
    return MachineRevisionContext(**(dict(
        revision_id=uuid4(), consultation_id=uuid4(), sequence=1,
        parent_revision_id=None, principal_id=uuid4(), provenance={
            "provider": "faster-whisper", "package_version": "synthetic",
            "model": "base", "model_digest": None, "configuration": {},
        }) | changes))


def evidence(**changes):
    return VerifiedAudioEvidence(**(dict(audio_id=uuid4(), sha256="a" * 64,
        byte_length=1, binding_origin="synthetic", duration_ms=3000,
        duration_method="synthetic") | changes))


def transcript(*segments, language="en"):
    return TimestampedTranscript(segments=tuple(TranscriptSegment(
        source_index=i, start_ms=start, end_ms=end, text=text)
        for i, (start, end, text) in enumerate(segments)), language=language)


def bundle():
    return build_machine_bundle(transcript((0, 2000, " café\n"), (1000, 3000, "")),
                                revision=context(), source=evidence())


def test_mapping_and_typed_scope_constraints():
    table = TranscriptSegmentRow.__table__
    assert table.schema == "public"
    fk, = table.foreign_key_constraints
    assert fk.name == "fk_segment_revision" and fk.ondelete == "RESTRICT"
    assert list(fk.column_keys) == ["revision_id", "consultation_id", "revision_kind"]
    assert [e.target_fullname for e in fk.elements] == [
        "public.artifact_revisions.id", "public.artifact_revisions.consultation_id",
        "public.artifact_revisions.kind"]
    assert {tuple(c.columns.keys()) for c in table.constraints if isinstance(c, sa.UniqueConstraint)} == {
        ("revision_id", "ordinal"), ("revision_id", "source_index"), ("id", "revision_id")}


def test_exact_machine_projection_and_no_text_or_overlap_fabrication():
    result = bundle()
    validate_bundle(result)
    doc = canonical_document(result)
    assert doc["segments"][0] == dict(source_index=0, start_ms=0, end_ms=2000,
        text=" café\n", timing_origin="asr", overlap=False, flags=[], quality={}, speaker_labels=[])
    assert doc["payload"]["warnings"] == [
        {"code": "DIARIZATION_NOT_RUN", "ordinals": []},
        {"code": "EMPTY_SEGMENT_TEXT", "ordinals": [1]}]
    assert result.content_hash == content_hash(doc)
    assert b'caf\xc3\xa9' in canonical_bytes(doc)
    assert [s.ordinal for s in result.segments] == [0, 1]


def test_empty_bundle_is_complete_and_warned():
    result = build_machine_bundle(transcript(), revision=context(), source=evidence())
    assert not result.segments
    assert result.payload["segment_count"] == 0
    assert canonical_document(result)["payload"]["warnings"][-1]["code"] == "EMPTY_TRANSCRIPT"
    validate_bundle(result)


@pytest.mark.parametrize("values", [
    {"duration_ms": True}, {"duration_ms": 0}, {"duration_ms": 2**63},
    {"byte_length": -1}, {"sha256": "bad"}, {"audio_id": "invalid"},
])
def test_invalid_source_evidence(values):
    with pytest.raises(ValueError):
        evidence(**values)


@pytest.mark.parametrize("value", ["\x00", "\ud800", "x" * 10001])
def test_unrepresentable_or_excess_text_rejected(value):
    with pytest.raises(ValueError):
        build_machine_bundle(transcript((0, 1, value)), revision=context(), source=evidence())


def test_duration_labels_and_source_permutation_are_not_silently_repaired():
    good = transcript((0, 1, "synthetic"))
    for bad in (
        good.model_copy(update={"segments": (good.segments[0].model_copy(update={"end_ms": 4000}),)}),
        good.model_copy(update={"segments": (good.segments[0].model_copy(update={"speaker_label": "speaker_0"}),)}),
        good.model_copy(update={"segments": (good.segments[0].model_copy(update={"source_index": 1}),)}),
    ):
        with pytest.raises(ValueError):
            build_machine_bundle(bad, revision=context(), source=evidence())


def test_bundle_metadata_is_deeply_immutable_and_not_shared_with_caller():
    provenance = dict(context().provenance)
    revision = context(provenance=provenance)
    provenance["model"] = "changed"
    result = build_machine_bundle(transcript(), revision=revision, source=evidence())
    assert result.revision.provenance["model"] == "base"
    with pytest.raises(TypeError):
        result.payload["warnings"][0]["code"] = "changed"


def test_metadata_ids_excluded_and_content_changes_detected():
    first = bundle()
    other = build_machine_bundle(transcript((0, 2000, " café\n"), (1000, 3000, "")),
                                 revision=context(), source=first.source)
    assert first.content_hash == other.content_hash
    changed = build_machine_bundle(transcript((0, 2000, "café"), (1000, 3000, "")),
                                   revision=context(), source=first.source)
    assert first.content_hash != changed.content_hash
    with pytest.raises(ValueError):
        validate_bundle(replace(first, content_hash="b" * 64))
    with pytest.raises(ValueError):
        validate_bundle(replace(first, segments=first.segments[:1]))


def test_golden_hash_and_explicit_semantic_empties():
    result = build_machine_bundle(transcript((0, 2000, " café\n"), (1000, 3000, "")),
                                 revision=context(), source=evidence(audio_id=UUID(int=1)))
    assert result.content_hash == "39e2f6a74f04b9a8182edf8cd2f7c4296e691025d1828e0aeb3f5809f7c259d7"
    document = canonical_document(result)
    del document["segments"][0]["speaker_labels"]
    assert content_hash(document) != result.content_hash


@pytest.mark.parametrize("field", ["start_ms", "end_ms", "text", "source_index"])
def test_model_copy_bypass_is_revalidated_before_hashing(field):
    original = transcript((0, 1, "synthetic"))
    malformed = original.model_copy(update={"segments": (
        original.segments[0].model_copy(update={field: True}),)})
    with pytest.raises(ValueError, match="^Invalid transcript storage data.$"):
        build_machine_bundle(malformed, revision=context(), source=evidence())


def test_source_order_ties_and_gaps_are_preserved_and_invalid_ties_rejected():
    ordered = TimestampedTranscript(segments=(
        TranscriptSegment(source_index=1, start_ms=0, end_ms=1, text="first"),
        TranscriptSegment(source_index=0, start_ms=2000, end_ms=3000, text="second")), language="en")
    result = build_machine_bundle(ordered, revision=context(), source=evidence())
    assert [s.source_index for s in result.segments] == [1, 0]
    assert [s.start_ms for s in result.segments] == [0, 2000]
    invalid_tie = ordered.model_copy(update={"segments": (ordered.segments[0],
        ordered.segments[1].model_copy(update={"start_ms": 0}),)})
    with pytest.raises(ValueError):
        build_machine_bundle(invalid_tie, revision=context(), source=evidence())


@pytest.mark.parametrize("provenance", [
    {"token": "synthetic"}, {"configuration": {"api_key": "synthetic"}},
    {"configuration": {"temperature": float("nan")}}, {"configuration": {"beam_size": True}},
])
def test_provenance_rejects_unapproved_or_invalid_configuration(provenance):
    original = dict(context().provenance)
    with pytest.raises(ValueError):
        context(provenance=original | provenance)


def test_full_canonical_size_limit():
    many = transcript(*[(i, i + 1, "x" * 10000) for i in range(220)])
    with pytest.raises(ValueError):
        build_machine_bundle(many, revision=context(), source=evidence(duration_ms=1000))


@pytest.mark.parametrize("ordinal", [1.0, True])
def test_warning_ordinals_require_integers_even_with_matching_hash(ordinal):
    from app.domain.transcript_persistence import thaw
    result = bundle()
    payload = thaw(result.payload)
    payload["warnings"][1]["ordinals"] = [ordinal]
    altered = replace(result, payload=payload)
    altered = replace(altered, content_hash=content_hash(canonical_document(altered)))
    with pytest.raises(ValueError):
        validate_bundle(altered)
