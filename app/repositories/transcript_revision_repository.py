"""Caller-owned machine storage transactions. No publication, inference or hidden commits."""
from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.database.models.v2.shared import ArtifactRevision, Consultation
from app.database.models.v2.transcript import TranscriptSegmentRow
from app.domain.transcript_persistence import (
    PROFILE, MAX_SEGMENTS, MachineRevisionContext, StoredSegment, StoredTranscript,
    TranscriptBundle, VerifiedAudioEvidence, integer, invalid, thaw, validate_bundle,
)


class TranscriptIntegrityError(ValueError):
    """Safe historical-content error; never repair immutable evidence."""


class TranscriptRepository(Protocol):
    def append_bundle(self, bundle: TranscriptBundle) -> None: ...
    def get_revision(self, consultation_id: UUID, revision_id: UUID) -> StoredTranscript | None: ...
    def list_segments(self, consultation_id: UUID, revision_id: UUID, *,
                      after_ordinal: int | None = None, limit: int = 500) -> tuple[StoredSegment, ...]: ...


def scoped_parent(consultation_id, revision_id):
    if not isinstance(consultation_id, UUID) or not isinstance(revision_id, UUID):
        invalid()
    parent = ArtifactRevision.__table__
    return sa.and_(parent.c.id == revision_id, parent.c.consultation_id == consultation_id,
        parent.c.kind == "transcript", parent.c.payload["transcript_storage"].as_string() == PROFILE)


def stored_segment(row):
    if (row["revision_kind"] != "transcript" or row["timing_origin"] != "asr"
            or row["overlap"] is not False or row["flags"] != [] or row["quality"] != {}):
        invalid()
    return StoredSegment(**{key: row[key] for key in StoredSegment.__dataclass_fields__})


class SQLTranscriptRepository:
    def __init__(self, session: Session):
        self.session = session

    def append_bundle(self, bundle: TranscriptBundle) -> None:
        validate_bundle(bundle)
        if not self.session.in_transaction():
            raise ValueError("A caller-owned transaction is required.")
        revision, source = bundle.revision, bundle.source
        # Acquire rather than infer a lock from ORM identity-map state. Avoid an
        # unrelated pending flush before validation and consultation serialization.
        with self.session.no_autoflush:
            audio_id = self.session.scalar(sa.select(Consultation.audio_id).where(
                Consultation.id == revision.consultation_id).with_for_update())
            if audio_id != source.audio_id:
                raise ValueError("Transcript consultation/source mismatch.")
            values = dict(id=revision.revision_id, consultation_id=revision.consultation_id,
                kind="transcript", sequence=revision.sequence, parent_revision_id=revision.parent_revision_id,
                source_transcript_id=None, source_soap_id=None, origin="ai", created_by=revision.principal_id,
                creator_kind="service", hash_version=bundle.hash_version, content_hash=bundle.content_hash,
                payload=thaw(bundle.payload), provenance=thaw(revision.provenance))
            if revision.created_at is not None:
                values["created_at"] = revision.created_at
            self.session.execute(ArtifactRevision.__table__.insert().values(**values))
            if bundle.segments:
                self.session.execute(TranscriptSegmentRow.__table__.insert(), [dict(
                    id=s.id, revision_id=s.revision_id, consultation_id=s.consultation_id,
                    revision_kind="transcript", ordinal=s.ordinal, source_index=s.source_index,
                    start_ms=s.start_ms, end_ms=s.end_ms, text=s.text, timing_origin="asr",
                    overlap=False, flags=[], quality={}) for s in bundle.segments])
            self.session.flush()

    def _segments(self, consultation_id, revision_id):
        child, parent = TranscriptSegmentRow.__table__, ArtifactRevision.__table__
        return sa.select(child).join(parent, sa.and_(child.c.revision_id == parent.c.id,
            child.c.consultation_id == parent.c.consultation_id, child.c.revision_kind == parent.c.kind)
        ).where(scoped_parent(consultation_id, revision_id)).order_by(child.c.ordinal)

    def list_segments(self, consultation_id: UUID, revision_id: UUID, *,
                      after_ordinal: int | None = None, limit: int = 500) -> tuple[StoredSegment, ...]:
        integer(limit, 1, 500)
        statement = self._segments(consultation_id, revision_id)
        if after_ordinal is not None:
            integer(after_ordinal)
            statement = statement.where(TranscriptSegmentRow.ordinal > after_ordinal)
        try:
            with self.session.no_autoflush:
                return tuple(stored_segment(row) for row in self.session.execute(statement.limit(limit)).mappings())
        except (ValueError, TypeError, KeyError):
            raise TranscriptIntegrityError("Transcript integrity check failed.") from None

    def find_segments(self, consultation_id: UUID, revision_id: UUID, segment_ids):
        if not segment_ids:
            return ()
        statement = self._segments(consultation_id, revision_id).where(
            TranscriptSegmentRow.id.in_(segment_ids))
        try:
            with self.session.no_autoflush:
                return tuple(stored_segment(row) for row in self.session.execute(statement).mappings())
        except (ValueError, TypeError, KeyError):
            raise TranscriptIntegrityError("Transcript integrity check failed.") from None

    def get_revision(self, consultation_id: UUID, revision_id: UUID) -> StoredTranscript | None:
        statement = sa.select(ArtifactRevision.__table__).where(scoped_parent(consultation_id, revision_id))
        with self.session.no_autoflush:
            row = self.session.execute(statement).mappings().one_or_none()
            if row is None:
                return None
            try:
                if row["origin"] != "ai" or row["creator_kind"] != "service" or row["source_transcript_id"] is not None or row["source_soap_id"] is not None:
                    invalid()
                binding = row["provenance"]["audio_identity"]
                source = VerifiedAudioEvidence(UUID(binding["audio_id"]), binding["sha256"],
                    binding["byte_length"], binding["binding_origin"], row["payload"]["audio_duration_ms"],
                    row["provenance"]["duration_method"])
                revision = MachineRevisionContext(row["id"], row["consultation_id"], row["sequence"],
                    row["parent_revision_id"], row["created_by"], row["provenance"], row["created_at"])
                segments = tuple(stored_segment(item) for item in self.session.execute(
                    self._segments(consultation_id, revision_id).limit(MAX_SEGMENTS + 1)).mappings())
                result = StoredTranscript(revision, source, row["payload"], segments,
                                          row["content_hash"], row["hash_version"])
                validate_bundle(result)
                return result
            except (ValueError, TypeError, KeyError, AttributeError):
                raise TranscriptIntegrityError("Transcript integrity check failed.") from None
