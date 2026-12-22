"""Explicit V2 generation and publication for a trusted worker, with no HTTP dispatch."""
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import ValidationError

from app.database.models.v2.shared import ArtifactRevision, AuditEvent
from app.domain.revisions import (
    RevisionRef, VersionConflict, content_hash, validate_authorship, validate_lineage,
)
from app.domain.soap_evidence import EVIDENCE_KEY, EvidenceDraft, EvidenceError, SourceSegment, compile_soap
from app.domain.transcript_persistence import PROFILE
from app.repositories.review_repository import SQLReviewRepository
from app.repositories.shared_repository import scoped_permissions
from app.repositories.transcript_revision_repository import SQLTranscriptRepository
from app.schemas.review import SOAPText
from app.services.soap.evidence_source import resolve_segments, source_segment

MODEL = "mistral:latest"
PROMPT = Path(__file__).resolve().parents[2] / "prompts" / "soap_evidence_prompt.txt"
PROMPT_TEXT = PROMPT.read_text(encoding="utf-8")
PROMPT_SHA256 = hashlib.sha256(PROMPT_TEXT.encode("utf-8")).hexdigest()
MAX_SOURCE_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 512 * 1024


@dataclass(frozen=True)
class SOAPSource:
    consultation_id: UUID
    transcript_revision_id: UUID
    version: int
    segments: tuple[SourceSegment, ...]


def _authorized(repo, consultation_id, identity, *, publish=False):
    consultation = (repo.consultation(consultation_id, lock=True) if publish
                    else repo.read_locked_consultation(consultation_id))
    actor = repo.principal(identity.issuer, identity.subject, lock=True)
    if (consultation is None or actor is None or actor.kind != "service"
            or not {"read", "edit"} <= scoped_permissions(repo.session, consultation, actor.id)):
        raise EvidenceError("SOAP generation source is unavailable.")
    return consultation, actor


def load_source(repo, consultation_id, identity):
    """Load the current source in a short caller-owned transaction."""
    consultation, _ = _authorized(repo, consultation_id, identity)
    revision = repo.revision(consultation_id, consultation.transcript_head_id)
    if revision is None or revision.kind != "transcript":
        raise EvidenceError("SOAP generation source is unavailable.")
    segments = []
    if revision.payload.get("transcript_storage") == PROFILE:
        reader = SQLTranscriptRepository(repo.session)
        after = None
        byte_count = 0
        while True:
            page = reader.list_segments(consultation_id, revision.id, after_ordinal=after)
            if not page:
                break
            for row in page:
                byte_count += len(row.text.encode("utf-8")) + 64
                if byte_count > MAX_SOURCE_BYTES:
                    raise EvidenceError("Transcript exceeds the structured SOAP input limit.")
                if row.text.strip():
                    segments.append(source_segment(row))
            after = page[-1].ordinal
    return SOAPSource(consultation_id, revision.id, consultation.version, tuple(segments))


def generate_draft(consultation_id, revision_id, segments, *, chat=None):
    """Run Mistral outside the storage transaction. Empty sources bypass inference."""
    if not segments:
        return None
    if any((source.consultation_id, source.transcript_revision_id) != (
        consultation_id, revision_id
    ) for source in segments):
        raise EvidenceError("SOAP evidence has an invalid source scope.")
    user_message = json.dumps(dict(
        consultation_id=str(consultation_id), transcript_revision_id=str(revision_id),
        segments=[{"id": str(source.id), "text": source.text} for source in segments],
    ), ensure_ascii=False)
    if len(user_message.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise EvidenceError("Transcript exceeds the structured SOAP input limit.")
    if chat is None:
        from ollama import chat
    response = chat(model=MODEL, format=EvidenceDraft.model_json_schema(),
                    options={"temperature": 0}, messages=[
                        {"role": "system", "content": PROMPT_TEXT},
                        {"role": "user", "content": user_message},
                    ])
    try:
        raw = response["message"]["content"]
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise ValueError
        draft = EvidenceDraft.model_validate_json(raw)
    except (KeyError, TypeError, ValueError):
        raise EvidenceError("The model returned unusable structured SOAP.") from None
    compile_soap(draft, consultation_id, revision_id, segments)
    return draft


def publish_draft(repo, source, identity, draft, *, request_id):
    """Validate again against stored rows and append a new immutable SOAP head."""
    if not repo.session.in_transaction():
        raise EvidenceError("A caller-owned transaction is required.")
    cid, transcript_id = source.consultation_id, source.transcript_revision_id
    consultation, actor = _authorized(repo, cid, identity, publish=True)
    if consultation.version != source.version or consultation.transcript_head_id != transcript_id:
        raise VersionConflict("The SOAP generation source changed.")
    if draft is None or not source.segments:
        raise EvidenceError("Structured SOAP requires transcript segments.")
    transcript = repo.revision(cid, transcript_id)
    parent = repo.revision(cid, consultation.soap_head_id) if consultation.soap_head_id else None
    if transcript is None or transcript.kind != "transcript" or transcript.payload.get("transcript_storage") != PROFILE:
        raise EvidenceError("SOAP generation source is unavailable.")
    try:
        draft = EvidenceDraft.model_validate(draft.model_dump(mode="json"))
        segments = resolve_segments(repo.session, draft, cid, transcript_id)
        sections = SOAPText.model_validate(compile_soap(draft, cid, transcript_id, segments))
    except ValidationError:
        raise EvidenceError("Invalid structured SOAP draft.") from None
    sequence = repo.next_sequence(cid, "soap")
    validate_authorship("ai", actor.kind, active=actor.active, mode=consultation.mode)
    validate_lineage(cid, "soap", sequence, source_transcript=RevisionRef(
        transcript.id, cid, transcript.kind, transcript.sequence),
        parent=RevisionRef(parent.id, cid, parent.kind, parent.sequence) if parent else None)
    payload = sections.model_dump() | {EVIDENCE_KEY: draft.model_dump(mode="json")}
    audio_identity = transcript.provenance.get("audio_identity")
    revision = ArtifactRevision(
        id=uuid4(), consultation_id=cid, kind="soap", sequence=sequence,
        parent_revision_id=parent.id if parent else None, source_transcript_id=transcript_id,
        origin="ai", created_by=actor.id, creator_kind=actor.kind, payload=payload,
        provenance=dict(model=MODEL, prompt_sha256=PROMPT_SHA256, audio_identity=audio_identity),
        content_hash=content_hash(dict(kind="soap", payload=payload, audio_identity=audio_identity,
                                       source_transcript_id=transcript_id)),
    )
    repo.append(revision)
    version = repo.advance_head(cid, "soap", revision.id, source.version)
    repo.append(AuditEvent(
        consultation_id=cid, actor_id=actor.id, action="soap.generated", target_type="soap",
        target_id=revision.id, request_id=request_id, consultation_version=version, safe_metadata={},
    ))
    return revision.id


def generate_current_soap(sessions, consultation_id, identity, *, request_id, chat=None):
    """Worker entry point. Return the new revision ID or None for a segmentless source."""
    with sessions.begin() as session:
        source = load_source(SQLReviewRepository(session), consultation_id, identity)
    draft = generate_draft(source.consultation_id, source.transcript_revision_id, source.segments, chat=chat)
    if draft is None:
        return None
    with sessions.begin() as session:
        return publish_draft(SQLReviewRepository(session), source, identity, draft, request_id=request_id)
