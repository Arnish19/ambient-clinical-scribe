"""Resolve generated SOAP evidence through the scoped V2 transcript repository."""
from pydantic import ValidationError

from app.domain.soap_evidence import (
    EVIDENCE_KEY, EvidenceDraft, EvidenceError, EvidenceView, SourceSegment, inspect_draft,
)
from app.repositories.transcript_revision_repository import (
    SQLTranscriptRepository, TranscriptIntegrityError,
)


def source_segment(row):
    return SourceSegment(id=row.id, consultation_id=row.consultation_id,
                         transcript_revision_id=row.revision_id, text=row.text,
                         start_ms=row.start_ms, end_ms=row.end_ms)


def resolve_segments(session, draft, consultation_id, revision_id):
    if (draft.consultation_id, draft.transcript_revision_id) != (consultation_id, revision_id):
        raise EvidenceError("SOAP evidence has an invalid source scope.")
    ids = sorted({identity for statement in draft.statements for identity in statement.segment_ids})
    return tuple(map(source_segment, SQLTranscriptRepository(session).find_segments(
        consultation_id, revision_id, ids)))


def evidence_view(session, generated):
    revision_id = generated.source_transcript_id
    if EVIDENCE_KEY not in generated.payload:
        return EvidenceView(status="unavailable", transcript_revision_id=revision_id)
    try:
        draft = EvidenceDraft.model_validate(generated.payload[EVIDENCE_KEY])
        segments = resolve_segments(session, draft, generated.consultation_id, revision_id)
        statements = inspect_draft(draft, generated.consultation_id, revision_id, segments)
    except (ValidationError, EvidenceError, TranscriptIntegrityError):
        return EvidenceView(status="invalid", transcript_revision_id=revision_id)
    return EvidenceView(status="available", transcript_revision_id=revision_id, statements=statements)
