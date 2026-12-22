"""Pure segment normalization: no model, settings, database or file imports."""

from collections.abc import Iterable
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Protocol

from app.schemas.transcript_segments import TimestampedTranscript, TranscriptSegment


class RawTranscriptSegment(Protocol):
    @property
    def start(self) -> int | float | Decimal: ...
    @property
    def end(self) -> int | float | Decimal: ...
    @property
    def text(self) -> str: ...


def _seconds(value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("Segment times must be finite non-negative numbers.")
    seconds = Decimal(str(value))
    if not seconds.is_finite() or seconds < 0:
        raise ValueError("Segment times must be finite non-negative numbers.")
    return seconds


def _milliseconds(seconds: Decimal, rounding: str) -> int:
    # An exact exponent shift scales by 1000 without decimal-context underflow
    # or precision loss before outward rounding, even for tiny positive values.
    sign, digits, exponent = seconds.as_tuple()
    scaled = Decimal((sign, digits, exponent + 3))
    return int(scaled.to_integral_value(rounding=rounding))


def normalize_transcription(
    raw_segments: Iterable[RawTranscriptSegment], *, language: str,
) -> TimestampedTranscript:
    """Round intervals outward; preserve raw text and original source indices.

    True zero/reversed/invalid intervals fail rather than fabricate speech or
    silently drop text. Stable sorting preserves emission order for start ties.
    """
    segments = []
    for source_index, raw in enumerate(raw_segments):
        start = _seconds(getattr(raw, "start", None))
        end = _seconds(getattr(raw, "end", None))
        if end <= start:
            raise ValueError("Provider segment end must be greater than start.")
        segments.append(TranscriptSegment(
            source_index=source_index,
            start_ms=_milliseconds(start, ROUND_FLOOR), end_ms=_milliseconds(end, ROUND_CEILING),
            text=getattr(raw, "text", None), speaker_label=getattr(raw, "speaker_label", None),
        ))
    return TimestampedTranscript(
        segments=tuple(sorted(segments, key=lambda segment: segment.start_ms)),
        language=language,
    )
