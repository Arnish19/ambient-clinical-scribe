"""Storage queries for the review commands, in the caller's shared V2 transaction."""
import sqlalchemy as sa

from app.database.models.v2.review import ICDRevisionItem
from app.database.models.v2.shared import ArtifactRevision, AuditEvent, Consultation
from app.domain.revisions import VersionConflict
from app.repositories.shared_repository import SQLSharedRepository


class SQLReviewRepository(SQLSharedRepository):
    def read_locked_consultation(self, consultation_id):
        return self.session.scalar(sa.select(Consultation).where(
            Consultation.id == consultation_id).with_for_update(read=True))

    def next_sequence(self, consultation_id, kind):
        return self.session.scalar(sa.select(sa.func.coalesce(sa.func.max(ArtifactRevision.sequence), 0) + 1)
                                   .where(ArtifactRevision.consultation_id == consultation_id,
                                          ArtifactRevision.kind == kind))

    def icd_items(self, revision):
        return list(self.session.scalars(sa.select(ICDRevisionItem).where(
            ICDRevisionItem.consultation_id == revision.consultation_id,
            ICDRevisionItem.revision_id == revision.id).order_by(ICDRevisionItem.ordinal)))

    def append_icd_items(self, items):
        self.session.add_all(items)
        self.session.flush()

    def finalized(self, consultation_id, icd_id):
        if icd_id is None:
            return None
        return self.session.scalar(sa.select(AuditEvent).where(
            AuditEvent.consultation_id == consultation_id, AuditEvent.target_id == icd_id,
            AuditEvent.target_type == "icd", AuditEvent.action == "review.finalized"
        ).order_by(AuditEvent.consultation_version.desc()).limit(1))

    def finalized_event(self, consultation_id, identity):
        return self.session.scalar(sa.select(AuditEvent).where(
            AuditEvent.consultation_id == consultation_id, AuditEvent.id == identity,
            AuditEvent.target_type == "icd", AuditEvent.action == "review.finalized",
        ))

    def advance_version(self, consultation_id, expected_version):
        result = self.session.execute(sa.update(Consultation).where(
            Consultation.id == consultation_id, Consultation.version == expected_version,
        ).values(version=Consultation.version + 1).returning(Consultation.version)).scalar_one_or_none()
        if result is None:
            raise VersionConflict("Consultation version changed.")
        return result
