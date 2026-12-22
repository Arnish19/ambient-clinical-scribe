"""Internal timed-ASR contracts; independent of the V1 ORM and response schema."""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TranscriptSegment(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    source_index: int = Field(ge=0)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    text: str
    speaker_label: str | None = None

    @field_validator("speaker_label", mode="before")
    @classmethod
    def unassigned_speaker(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        return value

    @model_validator(mode="after")
    def positive_duration(self) -> Self:
        if self.end_ms <= self.start_ms:
            raise ValueError("Segment end_ms must be greater than start_ms.")
        return self


class TimestampedTranscript(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    segments: tuple[TranscriptSegment, ...]
    language: str

    @model_validator(mode="after")
    def ordered_unique_segments(self) -> Self:
        if any(left.start_ms > right.start_ms for left, right in zip(self.segments, self.segments[1:])):
            raise ValueError("Segments must be chronological by start_ms.")
        if len({segment.source_index for segment in self.segments}) != len(self.segments):
            raise ValueError("Segment source indices must be unique.")
        return self

    @property
    def legacy_text(self) -> str:
        """The exact V1 strip-and-join projection, in provider emission order."""
        return " ".join(segment.text.strip() for segment in sorted(
            self.segments, key=lambda segment: segment.source_index))
