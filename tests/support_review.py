"""Synthetic V2 store and credential adapter shared by API and browser tests."""

from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import sessionmaker

from app.database.models.v2.shared import (
    ArtifactRevision, AudioAccessGrant, Consultation, ConsultationGrant, ReviewPrincipal, V2Base,
)

ORIGINAL = dict(subjective="Generated symptoms", objective="Generated findings",
                assessment="Generated assessment", plan="Generated plan")
EDITED = dict(subjective="Reviewed <symptoms> & context", objective="Reviewed findings\nSecond line",
              assessment="Reviewed assessment", plan="Reviewed plan")
NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)


@contextmanager
def synthetic_review(tmp_path, *, authenticate=None, evidence=False):
    from app.api.v2.review import router, review_session
    from app.database.models.v2.review import ICDRevisionItem
    from app.database.models.v2.transcript import TranscriptSegmentRow
    from app.domain.revisions import content_hash
    from app.domain.soap_evidence import EVIDENCE_KEY, EvidenceDraft, SourceSegment, Statement, compile_soap
    from app.domain.transcript_persistence import PROFILE
    from app.services.review import VerifiedIdentity

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'reviews.db'}",
                              execution_options={"schema_translate_map": {"public": None}})
    metadata = sa.MetaData()
    # Only the fixture's DDL changes. The ORM still binds and parses UUIDs.
    sqlite_types = {sa.UUID: sa.CHAR(32), JSONB: sa.JSON()}
    for source in V2Base.metadata.tables.values():
        if source.name not in {
            "review_principals", "consultations", "artifact_revisions", "consultation_grants",
            "audio_access_grants", "audit_events", "mutation_receipts", "icd_revision_items",
            "transcript_segments",
        }:
            continue
        sa.Table(source.name, metadata, *(sa.Column(
            column.name, sqlite_types.get(type(column.type), column.type),
            primary_key=column.primary_key,
            server_default=None if source.name == "transcript_segments" and isinstance(column.type, JSONB)
            else column.server_default,
        ) for column in source.columns))
    metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False)
    cid, other, transcript, generated, icd, reviewer, second, service, audio, other_audio = (
        UUID(f"a0000000-0000-4000-8000-{value:012x}") for value in range(1, 11)
    )
    segment = UUID("a0000000-0000-4000-8000-000000000011")

    def artifact(identity, kind, payload, source_transcript=None, source_soap=None):
        return ArtifactRevision(
            id=identity, consultation_id=cid, kind=kind, sequence=1, origin="ai",
            created_by=service, creator_kind="service", payload=payload, provenance={},
            source_transcript_id=source_transcript, source_soap_id=source_soap,
            content_hash=content_hash(dict(kind=kind, payload=payload, source_transcript_id=source_transcript,
                                           source_soap_id=source_soap)), created_at=NOW,
        )

    with sessions.begin() as db:
        for actor, subject, kind in ((reviewer, "reviewer", "human"), (second, "other", "human"),
                                     (service, "generator", "service")):
            db.add(ReviewPrincipal(id=actor, issuer="test-issuer", subject=subject,
                                   display_name=subject, kind=kind, active=True))
        for identity, owner, audio_id in ((cid, reviewer, audio), (other, second, other_audio)):
            db.add(Consultation(id=identity, audio_id=audio_id, mode="clinical", created_by=owner, version=4,
                                transcript_head_id=transcript if identity == cid else None,
                                soap_head_id=generated if identity == cid else None,
                                icd_head_id=icd if identity == cid else None))
            db.add(AudioAccessGrant(audio_id=audio_id, principal_id=owner, permission="read"))
            for permission in ("read", "edit", "review", "approve"):
                db.add(ConsultationGrant(consultation_id=identity, principal_id=owner, permission=permission))
        transcript_payload, soap_payload = {}, ORIGINAL
        if evidence:
            transcript_payload = {"transcript_storage": PROFILE}
            db.add(AudioAccessGrant(audio_id=audio, principal_id=service, permission="read"))
            for permission in ("read", "edit"):
                db.add(ConsultationGrant(consultation_id=cid, principal_id=service, permission=permission))
            source = SourceSegment(id=segment, consultation_id=cid, transcript_revision_id=transcript,
                                   text="Patient: No fever.", start_ms=1200, end_ms=2300)
            db.add(TranscriptSegmentRow(id=segment, consultation_id=cid, revision_id=transcript,
                                       ordinal=0, source_index=0, text=source.text, start_ms=1200,
                                       end_ms=2300, flags=[], quality={}))
            draft = EvidenceDraft(consultation_id=cid, transcript_revision_id=transcript, statements=[
                Statement(id="s1", section="subjective", text=source.text, segment_ids=[segment]),
                Statement(id="s2", section="objective", text="BP 120/80.", segment_ids=[]),
            ])
            soap_payload = compile_soap(draft, cid, transcript, [source]) | {
                EVIDENCE_KEY: draft.model_dump(mode="json"),
            }
        db.add_all([artifact(transcript, "transcript", transcript_payload),
                    artifact(generated, "soap", soap_payload, transcript),
                    artifact(icd, "icd", {}, transcript, generated)])
        for ordinal, (code, description) in enumerate([("R05", "Cough"), ("R51", "Headache")]):
            db.add(ICDRevisionItem(revision_id=icd, consultation_id=cid, ordinal=ordinal,
                                   code=code, description=description, decision="pending"))

    app = FastAPI()
    app.include_router(router, prefix="/api/v2")

    @app.middleware("http")
    async def synthetic_test_auth(request, call_next):
        headers = request.headers.getlist("Authorization")
        authorization = headers[0] if len(headers) == 1 else ""
        subjects = {"Bearer test-reviewer": ("reviewer", True), "Bearer test-other": ("other", True),
                    "Bearer test-no-entitlement": ("reviewer", False)}
        if authenticate is not None:
            identity = authenticate(authorization)
        else:
            subject = subjects.get(authorization)
            identity = VerifiedIdentity("test-issuer", *subject) if subject else None
        if identity is not None:
            request.scope["acs.verified_identity"] = identity
        return await call_next(request)

    def offline_session():
        with sessions() as db:
            yield db

    app.dependency_overrides[review_session] = offline_session

    try:
        yield SimpleNamespace(app=app, cid=cid, other=other, audio=audio, generated=generated, icd=icd,
                              transcript=transcript, segment=segment, reviewer=reviewer, sessions=sessions)
    finally:
        engine.dispose()
