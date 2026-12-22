"""Immutable machine transcript children; explicitly registered by V2 consumers."""
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.database.models.v2.shared import V2Base

TRANSCRIPT_TABLES = ("transcript_segments",)


class TranscriptSegmentRow(V2Base):
    __table__ = sa.Table("transcript_segments", V2Base.metadata,
        sa.Column("id", UUID(as_uuid=True), primary_key=True, default=uuid4),
        sa.Column("revision_id", UUID(as_uuid=True), nullable=False),
        sa.Column("consultation_id", UUID(as_uuid=True), nullable=False),
        sa.Column("revision_kind", sa.String(16), nullable=False, server_default="transcript"),
        sa.Column("ordinal", sa.BigInteger, nullable=False),
        sa.Column("source_index", sa.BigInteger, nullable=False),
        sa.Column("start_ms", sa.BigInteger, nullable=False),
        sa.Column("end_ms", sa.BigInteger, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("timing_origin", sa.String(16), nullable=False, server_default="asr"),
        sa.Column("overlap", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("flags", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("quality", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.ForeignKeyConstraint(["revision_id", "consultation_id", "revision_kind"],
            ["public.artifact_revisions.id", "public.artifact_revisions.consultation_id",
             "public.artifact_revisions.kind"], name="fk_segment_revision", ondelete="RESTRICT"),
        sa.UniqueConstraint("revision_id", "ordinal", name="uq_segment_ordinal"),
        sa.UniqueConstraint("revision_id", "source_index", name="uq_segment_source_index"),
        sa.UniqueConstraint("id", "revision_id", name="uq_segment_identity"),
        sa.CheckConstraint("revision_kind = 'transcript'", name="ck_segment_kind"),
        sa.CheckConstraint("ordinal >= 0 AND source_index >= 0", name="ck_segment_indices"),
        sa.CheckConstraint("start_ms >= 0 AND end_ms > start_ms", name="ck_segment_interval"),
        sa.CheckConstraint("char_length(text) <= 10000", name="ck_segment_text"),
        sa.CheckConstraint("timing_origin = 'asr' AND NOT overlap AND flags = '[]'::jsonb AND quality = '{}'::jsonb",
                           name="ck_segment_machine_profile"),
        sa.Index("ix_segment_revision_scope", "revision_id", "consultation_id", "revision_kind"))
