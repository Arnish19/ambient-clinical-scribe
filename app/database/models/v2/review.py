"""Ordered suggestion decisions attached to immutable V2 ICD revisions."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from app.database.models.v2.shared import V2Base


class ICDRevisionItem(V2Base):
    __table__ = sa.Table(
        "icd_revision_items", V2Base.metadata,
        sa.Column("revision_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("consultation_id", UUID(as_uuid=True), nullable=False),
        sa.Column("ordinal", sa.Integer, primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False, server_default="icd"),
        sa.Column("code", sa.String(16), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("decided_by", UUID(as_uuid=True),
                  sa.ForeignKey("public.review_principals.id", ondelete="RESTRICT")),
        sa.ForeignKeyConstraint(
            ["revision_id", "consultation_id", "kind"],
            ["public.artifact_revisions.id", "public.artifact_revisions.consultation_id",
             "public.artifact_revisions.kind"], name="fk_icd_item_revision", ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("revision_id", "code", name="uq_icd_item_code"),
        sa.CheckConstraint("kind = 'icd' AND ordinal >= 0", name="ck_icd_item_identity"),
        sa.CheckConstraint(
            "(decision = 'pending' AND decided_by IS NULL) OR "
            "(decision IN ('accepted', 'rejected') AND decided_by IS NOT NULL)",
            name="ck_icd_item_decision",
        ),
    )
