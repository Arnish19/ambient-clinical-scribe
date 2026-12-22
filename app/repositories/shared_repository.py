"""Internal storage boundary. Caller supplies a verified principal and unit of work.

No method authenticates, authorizes, commits, approves, or runs a provider.
Future command services must atomically include grants, receipt, audit and heads.
"""
from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.database.models.v2.shared import (ArtifactRevision, Consultation, ConsultationGrant,
                                            AudioAccessGrant, ReviewPrincipal, AuditEvent, MutationReceipt)
from app.domain.revisions import VersionConflict


class SharedRepository(Protocol):
    def principal(self, issuer: str, subject: str, *, lock: bool = False) -> ReviewPrincipal | None: ...
    def consultation(self, identity: UUID, *, lock: bool = False) -> Consultation | None: ...
    def revision(self, consultation_id: UUID, identity: UUID) -> ArtifactRevision | None: ...
    def receipt(self, scope: UUID, principal: UUID, route: str, key: str) -> MutationReceipt | None: ...
    def append(self, record: ArtifactRevision | AuditEvent | MutationReceipt) -> None: ...
    def advance_head(self, consultation_id: UUID, kind: str, revision_id: UUID,
                     expected_version: int) -> int: ...


class SQLSharedRepository:
    def __init__(self, session: Session):
        self.session = session

    def principal(self, issuer: str, subject: str, *, lock: bool = False) -> ReviewPrincipal | None:
        statement = sa.select(ReviewPrincipal).where(
            ReviewPrincipal.issuer == issuer, ReviewPrincipal.subject == subject,
            ReviewPrincipal.active.is_(True))
        return self.session.scalar(statement.with_for_update(read=True) if lock else statement)

    def consultation(self, identity: UUID, *, lock: bool = False) -> Consultation | None:
        statement = sa.select(Consultation).where(Consultation.id == identity)
        return self.session.scalar(statement.with_for_update() if lock else statement)

    def revision(self, consultation_id: UUID, identity: UUID) -> ArtifactRevision | None:
        return self.session.scalar(sa.select(ArtifactRevision).where(
            ArtifactRevision.consultation_id == consultation_id, ArtifactRevision.id == identity))

    def receipt(self, scope: UUID, principal: UUID, route: str, key: str) -> MutationReceipt | None:
        return self.session.scalar(sa.select(MutationReceipt).where(
            MutationReceipt.scope_key == scope, MutationReceipt.principal_id == principal,
            MutationReceipt.route_scope == route, MutationReceipt.idempotency_key == key))

    def append(self, record: ArtifactRevision | AuditEvent | MutationReceipt) -> None:
        if not isinstance(record, (ArtifactRevision, AuditEvent, MutationReceipt)):
            raise TypeError("Append accepts immutable history only.")
        self.session.add(record)
        self.session.flush()

    def advance_head(self, consultation_id: UUID, kind: str, revision_id: UUID,
                     expected_version: int) -> int:
        if kind not in {"transcript", "soap", "icd"} or type(expected_version) is not int or expected_version < 1:
            raise ValueError("Invalid head/version command.")
        statement = sa.update(Consultation).where(
            Consultation.id == consultation_id, Consultation.version == expected_version
        ).values({f"{kind}_head_id": revision_id, "version": Consultation.version + 1}).returning(Consultation.version)
        result = self.session.execute(statement).scalar_one_or_none()
        if result is None:
            raise VersionConflict("Consultation version changed or consultation is unavailable.")
        return result


def scoped_permissions(session, consultation, principal_id):
    permissions = set(session.scalars(sa.select(ConsultationGrant.permission).where(
        ConsultationGrant.consultation_id == consultation.id,
        ConsultationGrant.principal_id == principal_id).with_for_update(read=True)))
    audio = session.scalar(sa.select(AudioAccessGrant.id).where(
        AudioAccessGrant.audio_id == consultation.audio_id, AudioAccessGrant.principal_id == principal_id,
        AudioAccessGrant.permission == "read").with_for_update(read=True))
    return permissions if audio is not None else set()
