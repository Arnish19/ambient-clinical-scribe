"""Authorized review operations. The caller owns one transaction per request."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from uuid import UUID, uuid4

from app.database.models.v2.review import ICDRevisionItem
from app.database.models.v2.shared import ArtifactRevision, AuditEvent, MutationReceipt
from app.domain.revisions import (
    RevisionRef, content_hash, decide_save, receipt_replay, validate_authorship, validate_lineage,
)
from app.domain.soap_evidence import soap_text
from app.repositories.shared_repository import scoped_permissions
from app.schemas.review import FinalizedDocument, ReviewState, SavedICD, SavedSOAP, Suggestion
from app.services.soap.evidence_source import evidence_view
from app.utils.reviewed_pdf import FinalizedReview, PdfBuildError, ReviewedReport, build_reviewed_pdf


@dataclass(frozen=True)
class VerifiedIdentity:
    """Server-side output of trusted authentication middleware."""
    issuer: str
    subject: str
    active_clinician: bool = False


class ReviewError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


def unavailable():
    return ReviewError(404, "NOT_FOUND", "The requested review resource is unavailable.")


def stale():
    return ReviewError(409, "STALE_REVISION", "The review source changed. Reload the consultation.")


class ConsultationReview:
    def __init__(self, repo, consultation_id, identity, *, write=False):
        self.repo = repo
        self.consultation = (repo.consultation(consultation_id, lock=True) if write
                             else repo.read_locked_consultation(consultation_id))
        if self.consultation is None:
            raise unavailable()
        self.actor = repo.principal(identity.issuer, identity.subject, lock=True)
        if self.actor is None or (self.actor.kind == "demo" and self.consultation.mode != "demo"):
            raise unavailable()
        self.permissions = scoped_permissions(repo.session, self.consultation, self.actor.id)
        if "read" not in self.permissions:
            raise unavailable()
        self.clinician = identity.active_clinician is True

    def allowed(self, permission):
        return (
            permission in self.permissions
            and self.actor.kind in {"human", "demo"}
            and (permission != "approve" or self.consultation.mode == "demo" or self.clinician)
        )

    def revision(self, identity):
        return self.repo.revision(self.consultation.id, identity) if identity is not None else None

    def generated_from(self, revision, provenance_key):
        if revision.origin == "ai":
            return revision
        try:
            identity = UUID(revision.provenance.get(provenance_key, ""))
        except (ValueError, TypeError, AttributeError):
            return None
        source = self.revision(identity)
        if (source is not None and source.kind == revision.kind and source.origin == "ai"
                and source.source_transcript_id == revision.source_transcript_id
                and source.sequence < revision.sequence):
            return source
        return None

    def soap_sources(self):
        current = self.revision(self.consultation.soap_head_id)
        if current is None:
            raise unavailable()
        if current.source_transcript_id != self.consultation.transcript_head_id:
            raise stale()
        generated = self.generated_from(current, "generated_revision_id")
        if generated is None:
            raise stale()
        return current, generated

    def icd_sources(self, soap, generated):
        current = self.revision(self.consultation.icd_head_id)
        if current is None:
            return None, None
        suggestions = self.generated_from(current, "suggestion_revision_id")
        if (suggestions is None or suggestions.source_soap_id != generated.id
                or suggestions.source_transcript_id != soap.source_transcript_id):
            return None, None
        confirmed = current if (current.origin == "human" and current.source_soap_id == soap.id) else None
        return suggestions, confirmed

    def state(self):
        soap, generated = self.soap_sources()
        suggestions, confirmed = self.icd_sources(soap, generated)
        finalized = self.repo.finalized(self.consultation.id, confirmed.id if confirmed else None)
        return ReviewState(
            consultation_id=self.consultation.id, mode=self.consultation.mode, version=self.consultation.version,
            generated_revision_id=generated.id, generated_soap=soap_text(generated.payload),
            generated_evidence=evidence_view(self.repo.session, generated),
            soap_revision_id=soap.id, edited_soap=soap.payload if soap.id != generated.id else None,
            suggestion_revision_id=suggestions.id if suggestions else None,
            suggestions=[Suggestion(code=item.code, description=item.description)
                         for item in self.repo.icd_items(suggestions)] if suggestions else [],
            icd_revision_id=confirmed.id if confirmed else None,
            selected_codes=[item.code for item in self.selected_items(confirmed)] if confirmed else [],
            finalized_revision_id=finalized.id if finalized else None,
            status=("finalized" if finalized else "confirmed" if confirmed
                    else "draft" if soap.id != generated.id else "generated"),
            can_edit=self.allowed("edit"), can_confirm=self.allowed("review"),
            can_finalize=self.allowed("approve"),
        )

    def saved_soap(self, identity):
        soap = self.revision(identity)
        if soap is None or soap.kind != "soap":
            raise unavailable()
        generated = self.generated_from(soap, "generated_revision_id")
        if generated is None:
            raise unavailable()
        return SavedSOAP(revision_id=soap.id, parent_revision_id=soap.parent_revision_id,
                         source_transcript_id=soap.source_transcript_id, generated_revision_id=generated.id,
                         soap=soap_text(soap.payload))

    def selected_items(self, confirmed):
        return [item for item in self.repo.icd_items(confirmed) if item.decision == "accepted"]

    def saved_icd(self, identity):
        revision = self.revision(identity)
        if revision is None or revision.kind != "icd":
            raise unavailable()
        source = self.generated_from(revision, "suggestion_revision_id")
        if source is None:
            raise unavailable()
        items = self.repo.icd_items(revision)
        return SavedICD(revision_id=revision.id, source_soap_id=revision.source_soap_id,
                        suggestion_revision_id=source.id,
                        suggestions=[Suggestion(code=item.code, description=item.description) for item in items],
                        selected_codes=[item.code for item in items if item.decision == "accepted"],
                        confirmed=revision.origin == "human")

    def mutate(self, operation, body, expected, key, request_id):
        permission, handler = {
            "soap-revisions": ("edit", self.save_soap),
            "icd-confirmations": ("review", self.confirm_icd),
            "review-finalizations": ("approve", self.finalize),
        }[operation]
        if not self.allowed(permission):
            raise ReviewError(403, "FORBIDDEN", "Your account cannot perform this review action.")
        cid, version = self.consultation.id, self.consultation.version
        document = json.dumps([expected, body.model_dump(mode="json")], sort_keys=True, ensure_ascii=True)
        digest = hashlib.sha256(document.encode("ascii")).hexdigest()
        receipt = self.repo.receipt(cid, self.actor.id, operation, key)
        if receipt and receipt_replay(receipt.request_hash, digest):
            return receipt.result_ids["revision_id"], receipt.resulting_version, receipt.status_code, True

        decide_save(version, expected, None, None)
        result_id, resulting_version, status = handler(body, request_id)
        self.repo.append(MutationReceipt(
            consultation_id=cid, scope_key=cid, principal_id=self.actor.id, route_scope=operation,
            idempotency_key=key, request_hash=digest, result_ids={"revision_id": str(result_id)},
            resulting_version=resulting_version, status_code=status,
        ))
        return result_id, resulting_version, status, False

    def append_revision(self, kind, parent, transcript, *, soap=None, payload, provenance, items=()):
        consultation = self.consultation
        sequence = self.repo.next_sequence(consultation.id, kind)

        def ref(row):
            return RevisionRef(row.id, row.consultation_id, row.kind, row.sequence, row.source_transcript_id)

        validate_lineage(consultation.id, kind, sequence, parent=ref(parent),
                         source_transcript=ref(transcript), source_soap=ref(soap) if soap else None)
        validate_authorship("human", self.actor.kind, active=self.actor.active, mode=consultation.mode)
        audio_identity = transcript.provenance.get("audio_identity") or parent.provenance.get("audio_identity")
        provenance = {**provenance, "audio_identity": audio_identity}
        source_soap_id = soap.id if soap else None
        digest = content_hash(dict(kind=kind, payload=payload, audio_identity=audio_identity,
                                   source_transcript_id=transcript.id, source_soap_id=source_soap_id,
                                   items=items))
        revision = ArtifactRevision(
            id=uuid4(), consultation_id=consultation.id, kind=kind, sequence=sequence,
            parent_revision_id=parent.id, source_transcript_id=transcript.id, source_soap_id=source_soap_id,
            origin="human", created_by=self.actor.id, creator_kind=self.actor.kind,
            content_hash=digest, payload=payload, provenance=provenance,
        )
        self.repo.append(revision)
        return revision

    def audit(self, operation, kind, target, version, request_id, *, metadata=None, identity=None):
        self.repo.append(AuditEvent(
            id=identity or uuid4(), consultation_id=self.consultation.id, actor_id=self.actor.id,
            action=operation, target_type=kind, target_id=target, request_id=request_id,
            consultation_version=version, safe_metadata=metadata or {},
        ))

    def advance_head(self, revision, request_id, operation):
        version = self.repo.advance_head(self.consultation.id, revision.kind, revision.id,
                                         self.consultation.version)
        self.audit(operation, revision.kind, revision.id, version, request_id)
        return revision.id, version, 201

    def save_soap(self, body, request_id):
        current, generated = self.soap_sources()
        if body.base_revision_id != current.id or body.generated_revision_id != generated.id:
            raise stale()
        payload = body.soap.model_dump()
        if payload == soap_text(current.payload):
            self.audit("review.no_op", current.kind, current.id, self.consultation.version, request_id)
            return current.id, self.consultation.version, 200
        revision = self.append_revision(
            "soap", current, self.revision(current.source_transcript_id), payload=payload,
            provenance={"generated_revision_id": str(generated.id), "edit_reason": body.edit_reason},
        )
        return self.advance_head(revision, request_id, "review.soap_saved")

    def confirm_icd(self, body, request_id):
        soap, generated = self.soap_sources()
        suggestions, confirmed = self.icd_sources(soap, generated)
        if suggestions is None or body.suggestion_revision_id != suggestions.id or body.soap_revision_id != soap.id:
            raise stale()
        items = self.repo.icd_items(suggestions)
        chosen = set(body.selected_codes)
        if chosen - {item.code for item in items}:
            raise ReviewError(422, "INVALID_SELECTION", "Select only codes suggested for this consultation.")
        if confirmed and chosen == {item.code for item in self.selected_items(confirmed)}:
            self.audit("review.no_op", confirmed.kind, confirmed.id, self.consultation.version, request_id)
            return confirmed.id, self.consultation.version, 200

        parent = self.revision(self.consultation.icd_head_id)
        prior = {item.code: item for item in self.repo.icd_items(confirmed)} if confirmed else {}
        decisions = [
            dict(code=item.code, description=item.description,
                 decision="accepted" if item.code in chosen else "rejected")
            for item in items
        ]
        revision = self.append_revision(
            "icd", parent, self.revision(soap.source_transcript_id), soap=soap,
            payload=suggestions.payload, items=decisions,
            provenance={"suggestion_revision_id": str(suggestions.id)},
        )
        self.repo.append_icd_items([
            ICDRevisionItem(revision_id=revision.id, consultation_id=self.consultation.id,
                            ordinal=ordinal, **decision,
                            decided_by=prior[decision["code"]].decided_by
                            if decision["code"] in prior and prior[decision["code"]].decision == decision["decision"]
                            else self.actor.id)
            for ordinal, decision in enumerate(decisions)
        ])
        return self.advance_head(revision, request_id, "review.icd_confirmed")

    def finalize(self, body, request_id):
        soap, generated = self.soap_sources()
        _, confirmed = self.icd_sources(soap, generated)
        if confirmed is None or soap.id != body.soap_revision_id or confirmed.id != body.icd_revision_id:
            raise ReviewError(409, "CONFIRMATION_REQUIRED", "Confirm ICD selections for the current SOAP before finalizing.")
        if self.repo.finalized(self.consultation.id, confirmed.id):
            raise ReviewError(409, "ALREADY_FINALIZED", "The current review is already finalized.")
        identity = uuid4()
        created_at = datetime.now(timezone.utc)
        # Validate renderability before recording a finalized review.
        self.build_pdf(soap.payload, self.selected_items(confirmed), identity, created_at)
        version = self.repo.advance_version(self.consultation.id, self.consultation.version)
        self.audit("review.finalized", "icd", confirmed.id, version, request_id, identity=identity,
                   metadata={"soap_revision_id": str(soap.id), "mode": self.consultation.mode,
                             "rendered_at": created_at.isoformat(), "attestation": True})
        return identity, version, 201

    def finalized_document(self, identity):
        event = self.repo.finalized_event(self.consultation.id, identity)
        if event is None:
            raise unavailable()
        icd = self.revision(event.target_id)
        soap = self.revision(icd.source_soap_id) if icd and icd.kind == "icd" else None
        if soap is None or event.safe_metadata["soap_revision_id"] != str(soap.id):
            raise unavailable()
        return FinalizedDocument(
            revision_id=event.id, consultation_id=self.consultation.id, mode=self.consultation.mode,
            soap_revision_id=soap.id, icd_revision_id=icd.id, soap=soap_text(soap.payload),
            selected_icd=[Suggestion(code=item.code, description=item.description) for item in self.selected_items(icd)],
            finalized_at=datetime.fromisoformat(event.safe_metadata["rendered_at"]),
            current=(soap.id == self.consultation.soap_head_id and icd.id == self.consultation.icd_head_id
                     and soap.source_transcript_id == self.consultation.transcript_head_id),
        )

    def finalized_pdf(self, identity):
        document = self.finalized_document(identity)
        if not document.current:
            raise stale()
        return self.build_pdf(document.soap.model_dump(), document.selected_icd, identity, document.finalized_at)

    def build_pdf(self, soap, items, identity, created_at):
        report = ReviewedReport(
            audio_id=str(self.consultation.audio_id),
            soap=tuple((section.title(), soap[section]) for section in ("subjective", "objective", "assessment", "plan")),
            icd=tuple((item.code, item.description) for item in items),
        )
        try:
            return build_reviewed_pdf(report, created_at, finalized=FinalizedReview(
                str(self.consultation.id), str(identity), self.consultation.mode))
        except PdfBuildError as exc:
            raise ReviewError(422, "PDF_TEXT_UNAVAILABLE", str(exc)) from exc
