import json
from uuid import UUID

import pytest

from app.domain.soap_evidence import (
    EvidenceDraft, EvidenceError, SourceSegment, Statement, compile_soap, inspect_draft,
)


CID, REV, SEG, OTHER = (UUID(int=i) for i in range(1, 5))
NEGATION = "Patient: No fever."
UNCERTAINTY = "Clinician: It might be irritation."


def draft(text=NEGATION, *, ref=SEG, section="subjective", cid=CID, rev=REV):
    return EvidenceDraft(consultation_id=cid, transcript_revision_id=rev, statements=[
        Statement(id="s1", section=section, text=text, segment_ids=[ref] if ref else []),
    ])


def sources(*, cid=CID, rev=REV, text=NEGATION):
    return [SourceSegment(id=SEG, consultation_id=cid, transcript_revision_id=rev,
                          text=text, start_ms=None, end_ms=None)]


def test_resolves_real_snippet_preserving_negation_and_unknown_timing():
    note = compile_soap(draft(), CID, REV, sources())
    assert note["subjective"] == NEGATION
    assert note["objective"] == "Not documented in transcript"
    result = inspect_draft(draft(), CID, REV, sources())
    assert result[0].status == "linked"
    assert result[0].sources[0].text == NEGATION
    assert result[0].sources[0].start_ms is None
    assert result[0].sources[0].end_ms is None


@pytest.mark.parametrize("kwargs,segments", [
    ({"ref": OTHER}, sources()),
    ({"cid": OTHER}, sources()),
    ({"rev": OTHER}, sources()),
    ({}, sources(cid=OTHER)),
    ({}, sources(rev=OTHER)),
])
def test_invalid_links_cannot_be_published(kwargs, segments):
    with pytest.raises(EvidenceError):
        compile_soap(draft(**kwargs), CID, REV, segments)


@pytest.mark.parametrize("text,section,ref", [
    ("Patient has fever.", "subjective", SEG),
    ("BP 120/80.", "objective", SEG),
    (NEGATION, "objective", SEG),
    ("BP 120/80.", "objective", None),
])
def test_unattributed_or_unusable_proposals_stay_out_of_editor(text, section, ref):
    proposed = draft(text, section=section, ref=ref)
    assert compile_soap(proposed, CID, REV, sources())[section] == "Not documented in transcript"
    assert inspect_draft(proposed, CID, REV, sources())[0].status == "unsupported"


def test_uncertainty_is_copied_verbatim():
    proposed = draft(UNCERTAINTY, section="assessment")
    assert compile_soap(proposed, CID, REV, sources(text=UNCERTAINTY))["assessment"] == UNCERTAINTY


def test_malformed_model_output_has_safe_error():
    from app.services.soap.evidence_generation import generate_draft

    with pytest.raises(EvidenceError, match="unusable structured SOAP") as error:
        generate_draft(CID, REV, sources(), chat=lambda **_: {"message": {"content":
            json.dumps({"subjective": "sensitive model output", "verified": True})}})
    assert "sensitive" not in str(error.value)


def test_segmentless_source_does_not_call_model():
    from app.services.soap.evidence_generation import generate_draft

    def unexpected(**_):
        pytest.fail("Segmentless generation must never call the model.")

    assert generate_draft(CID, REV, (), chat=unexpected) is None
