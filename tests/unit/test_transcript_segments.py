from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.schemas.transcript_segments import TimestampedTranscript, TranscriptSegment
from app.services.transcript.segment_normalization import normalize_transcription


def raw(start=0, end=1, text=" synthetic ", **metadata):
    return SimpleNamespace(start=start, end=end, text=text, **metadata)


@pytest.mark.parametrize("start,end,expected", [
    (0, 1, (0, 1000)),
    (0.001, 0.002, (1, 2)),
    (1.2345, 2.3456, (1234, 2346)),
    (1.001, 1.002, (1001, 1002)),
    (0.0001, 0.0002, (0, 1)),
    (0.9999, 1.0001, (999, 1001)),
    (Decimal("1.0000000000000000001"), Decimal("1.0000000000000000002"), (1000, 1001)),
    (Decimal("1e-1000100"), Decimal("2e-1000100"), (0, 1)),
])
def test_outward_millisecond_rounding_preserves_positive_duration(start, end, expected):
    segment = normalize_transcription([raw(start, end)], language="en").segments[0]
    assert (segment.start_ms, segment.end_ms) == expected
    assert type(segment.start_ms) is int
    assert type(segment.end_ms) is int


def test_stable_chronological_order_preserves_source_order_for_legacy_text():
    result = normalize_transcription([
        raw(2, 3, " third "), raw(0, 1, " first "), raw(0, 0.5, " second "),
    ], language="en")
    assert [segment.start_ms for segment in result.segments] == [0, 0, 2000]
    assert [segment.source_index for segment in result.segments] == [1, 2, 0]
    assert [segment.text for segment in result.segments] == [" first ", " second ", " third "]
    assert result.legacy_text == "third first second"


def test_overlaps_and_gaps_are_retained_without_merging_or_filling():
    result = normalize_transcription([raw(0, 2), raw(1, 3), raw(5, 6)], language="en")
    assert [(segment.start_ms, segment.end_ms) for segment in result.segments] == [
        (0, 2000), (1000, 3000), (5000, 6000)]


def test_sub_millisecond_gaps_can_quantize_to_overlap_without_merging_text():
    result = normalize_transcription([raw(0, 0.0001, "one"), raw(0.0002, 0.0003, "two")], language="en")
    assert [(segment.start_ms, segment.end_ms) for segment in result.segments] == [(0, 1), (0, 1)]
    assert [segment.text for segment in result.segments] == ["one", "two"]
    assert all(segment.speaker_label is None for segment in result.segments)


def test_text_is_exact_and_legacy_projection_matches_original_join():
    texts = ["  café\n", "", " \t ", " next\tword  "]
    result = normalize_transcription([raw(i, i + 1, text) for i, text in enumerate(texts)], language="fr")
    assert [segment.text for segment in result.segments] == texts
    assert result.legacy_text == " ".join(text.strip() for text in texts)
    assert result.language == "fr"


@pytest.mark.parametrize("start,end", [
    (-1, 1), (1, 1), (2, 1), (float("nan"), 1), (0, float("inf")),
    (float("-inf"), 1), (None, 1), (0, None), (True, 1), (0, False), ("0", 1),
])
def test_invalid_or_zero_duration_provider_intervals_are_rejected(start, end):
    with pytest.raises(ValueError):
        normalize_transcription([raw(start, end)], language="en")


@pytest.mark.parametrize("label", [None, "", " \t "])
def test_unassigned_speaker_labels_are_none(label):
    result = normalize_transcription([raw(speaker_label=label)], language="en")
    assert result.segments[0].speaker_label is None


def test_missing_speaker_is_unassigned_and_roles_are_not_inferred():
    result = normalize_transcription([raw(text="Doctor and Patient are mentioned.", role="clinician")], language="en")
    assert result.segments[0].speaker_label is None
    assert "role" not in result.segments[0].model_dump()


def test_explicit_neutral_speaker_label_is_preserved():
    result = normalize_transcription([raw(speaker_label="speaker_0")], language="en")
    assert result.segments[0].speaker_label == "speaker_0"


def test_empty_transcription_keeps_language_and_empty_legacy_text():
    result = normalize_transcription(iter(()), language="en")
    assert result.segments == ()
    assert result.legacy_text == ""
    assert result.language == "en"


@pytest.mark.parametrize("changes", [
    {"start_ms": -1}, {"start_ms": 1}, {"end_ms": 0},
    {"start_ms": 0.0}, {"end_ms": True}, {"text": 42},
    {"source_index": -1}, {"speaker_label": 1},
])
def test_typed_segment_rejects_invalid_or_coerced_fields(changes):
    fields = {"source_index": 0, "start_ms": 0, "end_ms": 1, "text": "synthetic"}
    with pytest.raises(ValidationError):
        TranscriptSegment(**(fields | changes))


def test_contracts_are_immutable_and_result_rejects_wrong_order_or_duplicate_indices():
    first = TranscriptSegment(source_index=0, start_ms=0, end_ms=1000, text="synthetic")
    later = TranscriptSegment(source_index=1, start_ms=1000, end_ms=2000, text="synthetic")
    with pytest.raises(ValidationError):
        first.start_ms = 10
    with pytest.raises(ValidationError):
        TimestampedTranscript(segments=(later, first), language="en")
    with pytest.raises(ValidationError):
        TimestampedTranscript(segments=(first, first), language="en")


def test_generator_is_consumed_once_and_failures_propagate_without_partial_result():
    def failing():
        yield raw()
        raise RuntimeError("Synthetic provider failure")

    with pytest.raises(RuntimeError, match="Synthetic provider failure"):
        normalize_transcription(failing(), language="en")


def test_missing_timings_are_not_invented_from_flat_text():
    with pytest.raises(ValueError):
        normalize_transcription([SimpleNamespace(text="synthetic")], language="en")
