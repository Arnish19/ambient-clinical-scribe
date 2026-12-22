"""Structured, extractive SOAP drafts and deterministic transcript attribution."""
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SECTIONS = ("subjective", "objective", "assessment", "plan")
NOT_DOCUMENTED = "Not documented in transcript"
EVIDENCE_KEY = "source_evidence"
EVIDENCE_VERSION = "soap-evidence-v1"
Section = Literal["subjective", "objective", "assessment", "plan"]
StatementID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,40}$")]

# A conservative allowlist for objective excerpts, to keep patient-reported
# results, questions and plans out of the objective section.
_OBSERVATION = re.compile(
    r"^(?:(?:clinician|doctor|d):\s*)?(?:on (?:physical )?exam(?:ination)?\b|"
    r"(?:i|we) measured\b)", re.IGNORECASE,
)
NON_OBJECTIVE = re.compile(
    r"\b(?:will|would|could|should|might|may|plan(?:s|ned|ning)?|"
    r"order(?:s|ed|ing)?|pending|recommend(?:s|ed|ing)?|going to|"
    r"not (?:done|performed|measured|checked|available))\b", re.IGNORECASE,
)


class EvidenceError(ValueError):
    """Safe failure without provider content or transcript text."""


class EvidenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceSegment(EvidenceModel):
    id: UUID
    consultation_id: UUID
    transcript_revision_id: UUID
    text: str = Field(max_length=10000)
    start_ms: int | None = Field(ge=0, strict=True)
    end_ms: int | None = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def interval(self):
        if (self.start_ms is None) != (self.end_ms is None) or (
            self.start_ms is not None and self.end_ms <= self.start_ms
        ):
            raise ValueError("Invalid source interval.")
        return self


class Statement(EvidenceModel):
    id: StatementID
    section: Section
    text: str = Field(min_length=1, max_length=3000)
    segment_ids: tuple[UUID, ...] = Field(max_length=1)

    @field_validator("text")
    @classmethod
    def usable_text(cls, value):
        if not value.strip() or any(ord(char) < 32 and char not in "\r\n\t" for char in value):
            raise ValueError("Invalid statement text.")
        return value


class EvidenceDraft(EvidenceModel):
    version: Literal["soap-evidence-v1"] = EVIDENCE_VERSION
    consultation_id: UUID
    transcript_revision_id: UUID
    statements: tuple[Statement, ...] = Field(max_length=120)

    @model_validator(mode="after")
    def unique_statements(self):
        if len({statement.id for statement in self.statements}) != len(self.statements):
            raise ValueError("Duplicate statement identifier.")
        return self


class StatementEvidence(EvidenceModel):
    id: StatementID
    section: Section
    text: str
    status: Literal["linked", "unsupported", "invalid"]
    sources: tuple[SourceSegment, ...] = ()


class EvidenceView(EvidenceModel):
    status: Literal["available", "unavailable", "invalid"]
    transcript_revision_id: UUID | None = None
    statements: tuple[StatementEvidence, ...] = ()


def inspect_draft(draft, consultation_id, revision_id, segments):
    if (draft.consultation_id, draft.transcript_revision_id) != (consultation_id, revision_id):
        raise EvidenceError("SOAP evidence has an invalid source scope.")
    by_id = {
        segment.id: segment for segment in segments
        if (segment.consultation_id, segment.transcript_revision_id) == (consultation_id, revision_id)
    }
    results = []
    for statement in draft.statements:
        segment = by_id.get(statement.segment_ids[0]) if statement.segment_ids else None
        if segment is None:
            status = "invalid" if statement.segment_ids else "unsupported"
        elif statement.text != segment.text or (
            statement.section == "objective"
            and ("?" in segment.text or not _OBSERVATION.match(segment.text.strip())
                 or NON_OBJECTIVE.search(segment.text))
        ):
            status = "unsupported"
        else:
            status = "linked"
        results.append(StatementEvidence(
            id=statement.id, section=statement.section, text=statement.text, status=status,
            sources=(segment,) if segment is not None else (),
        ))
    return tuple(results)


def compile_soap(draft, consultation_id, revision_id, segments):
    """Project exact eligible quotes and keep excluded proposals inspectable."""
    sections = {section: [] for section in SECTIONS}
    for item in inspect_draft(draft, consultation_id, revision_id, segments):
        if item.status == "invalid":
            raise EvidenceError("SOAP evidence references an unavailable segment.")
        if item.status == "linked":
            sections[item.section].append(item.sources[0].text)
    return {
        section: "\n".join(dict.fromkeys(values)) or NOT_DOCUMENTED
        for section, values in sections.items()
    }


def soap_text(payload):
    """Project the original SOAP text contract for review and PDF consumers."""
    return {key: value for key, value in payload.items() if key != EVIDENCE_KEY}
