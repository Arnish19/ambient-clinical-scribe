"""Shared revision envelope; no authentication, approvals or transcript children."""
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase

from app.database.models.audio import Audio
from app.domain.revisions import CONTENT_HASH_VERSION


class V2Base(DeclarativeBase):
    metadata = sa.MetaData(schema="public")


# A copied FK target, never a second Audio mapping or a migration create target.
Audio.__table__.to_metadata(V2Base.metadata, schema="public")
SHARED_TABLES = ("review_principals", "audio_access_grants", "consultations",
                 "consultation_grants", "artifact_revisions", "audit_events", "mutation_receipts")


def identifier():
    return sa.Column("id", UUID(as_uuid=True), primary_key=True, default=uuid4)


def timestamp():
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def fk(column, target):
    return sa.Column(column, UUID(as_uuid=True), sa.ForeignKey(target, ondelete="RESTRICT"), nullable=False, index=True)


class ReviewPrincipal(V2Base):
    __table__ = sa.Table("review_principals", V2Base.metadata,
        identifier(), sa.Column("issuer", sa.Text, nullable=False), sa.Column("subject", sa.Text, nullable=False),
        sa.Column("display_name", sa.Text, nullable=False), sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()), timestamp(),
        sa.UniqueConstraint("issuer", "subject", name="uq_principal_identity"),
        sa.UniqueConstraint("id", "kind", name="uq_principal_kind"),
        sa.CheckConstraint("kind IN ('human','service','demo')", name="ck_principal_kind"),
        sa.CheckConstraint("length(btrim(issuer)) > 0 AND length(btrim(subject)) > 0", name="ck_principal_identity"))


class AudioAccessGrant(V2Base):
    __table__ = sa.Table("audio_access_grants", V2Base.metadata,
        identifier(), fk("audio_id", "public.audio_files.id"), fk("principal_id", "public.review_principals.id"),
        sa.Column("permission", sa.String(16), nullable=False),
        sa.UniqueConstraint("audio_id", "principal_id", "permission", name="uq_audio_grant"),
        sa.CheckConstraint("permission IN ('read','attach')", name="ck_audio_permission"))


def head_columns(kind):
    return (sa.Column(f"{kind}_head_id", UUID(as_uuid=True), index=True),
            sa.Column(f"{kind}_head_kind", sa.String(16), nullable=False, server_default=kind),
            sa.CheckConstraint(f"{kind}_head_kind = '{kind}'", name=f"ck_head_{kind}"),
            sa.ForeignKeyConstraint([f"{kind}_head_id", "id", f"{kind}_head_kind"],
                ["public.artifact_revisions.id", "public.artifact_revisions.consultation_id", "public.artifact_revisions.kind"],
                name=f"fk_head_{kind}", ondelete="RESTRICT", use_alter=True))


class Consultation(V2Base):
    __table__ = sa.Table("consultations", V2Base.metadata,
        identifier(), fk("audio_id", "public.audio_files.id"), fk("created_by", "public.review_principals.id"),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("version", sa.BigInteger, nullable=False, server_default="1"), timestamp(),
        *head_columns("transcript"), *head_columns("soap"), *head_columns("icd"),
        sa.UniqueConstraint("audio_id", name="uq_consultation_audio"),
        sa.CheckConstraint("mode IN ('clinical','demo')", name="ck_consultation_mode"),
        sa.CheckConstraint("version >= 1", name="ck_consultation_version"),
        sa.Index("ix_consultation_created", "created_at", "id"))


class ConsultationGrant(V2Base):
    __table__ = sa.Table("consultation_grants", V2Base.metadata,
        identifier(), fk("consultation_id", "public.consultations.id"), fk("principal_id", "public.review_principals.id"),
        sa.Column("permission", sa.String(16), nullable=False),
        sa.UniqueConstraint("consultation_id", "principal_id", "permission", name="uq_consultation_grant"),
        sa.CheckConstraint("permission IN ('read','edit','review','approve')", name="ck_consultation_permission"))


class ArtifactRevision(V2Base):
    __table__ = sa.Table("artifact_revisions", V2Base.metadata,
        identifier(), fk("consultation_id", "public.consultations.id"),
        sa.Column("kind", sa.String(16), nullable=False), sa.Column("sequence", sa.BigInteger, nullable=False),
        sa.Column("parent_revision_id", UUID(as_uuid=True), index=True),
        sa.Column("source_transcript_id", UUID(as_uuid=True), index=True),
        sa.Column("source_soap_id", UUID(as_uuid=True), index=True),
        sa.Column("transcript_kind", sa.String(16), nullable=False, server_default="transcript"),
        sa.Column("soap_kind", sa.String(16), nullable=False, server_default="soap"),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("created_by", UUID(as_uuid=True), nullable=False, index=True),
        sa.Column("creator_kind", sa.String(16), nullable=False), timestamp(),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("hash_version", sa.String(32), nullable=False, server_default=CONTENT_HASH_VERSION),
        sa.Column("payload", JSONB, nullable=False), sa.Column("provenance", JSONB, nullable=False),
        sa.UniqueConstraint("consultation_id", "kind", "sequence", name="uq_revision_sequence"),
        sa.UniqueConstraint("id", "consultation_id", "kind", name="uq_revision_typed"),
        sa.UniqueConstraint("id", "consultation_id", "source_transcript_id", name="uq_revision_source"),
        sa.ForeignKeyConstraint(["created_by", "creator_kind"], ["public.review_principals.id", "public.review_principals.kind"], name="fk_revision_author", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["parent_revision_id", "consultation_id", "kind"], ["public.artifact_revisions.id", "public.artifact_revisions.consultation_id", "public.artifact_revisions.kind"], name="fk_revision_parent", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["source_transcript_id", "consultation_id", "transcript_kind"], ["public.artifact_revisions.id", "public.artifact_revisions.consultation_id", "public.artifact_revisions.kind"], name="fk_revision_transcript", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["source_soap_id", "consultation_id", "soap_kind"], ["public.artifact_revisions.id", "public.artifact_revisions.consultation_id", "public.artifact_revisions.kind"], name="fk_revision_soap", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["source_soap_id", "consultation_id", "source_transcript_id"], ["public.artifact_revisions.id", "public.artifact_revisions.consultation_id", "public.artifact_revisions.source_transcript_id"], name="fk_revision_soap_lineage", ondelete="RESTRICT"),
        sa.CheckConstraint("kind IN ('transcript','soap','icd') AND sequence > 0", name="ck_revision_kind_sequence"),
        sa.CheckConstraint("transcript_kind = 'transcript' AND soap_kind = 'soap'", name="ck_revision_source_kinds"),
        sa.CheckConstraint("(kind='transcript' AND source_transcript_id IS NULL AND source_soap_id IS NULL) OR (kind='soap' AND source_transcript_id IS NOT NULL AND source_soap_id IS NULL) OR (kind='icd' AND source_transcript_id IS NOT NULL AND source_soap_id IS NOT NULL)", name="ck_revision_sources"),
        sa.CheckConstraint("(origin='ai' AND creator_kind='service') OR (origin='human' AND creator_kind IN ('human','demo')) OR (origin='legacy_import' AND creator_kind IN ('human','service','demo'))", name="ck_revision_authorship"),
        sa.CheckConstraint("origin <> 'human' OR sequence = 1 OR parent_revision_id IS NOT NULL", name="ck_revision_human_parent"),
        sa.CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="ck_revision_hash"),
        sa.CheckConstraint("hash_version = 'acs-content-v1'", name="ck_revision_hash_version"),
        sa.CheckConstraint("jsonb_typeof(payload)='object' AND jsonb_typeof(provenance)='object' AND NOT (payload ?| ARRAY['segments','speakers','items'])", name="ck_revision_envelope"))


class AuditEvent(V2Base):
    __table__ = sa.Table("audit_events", V2Base.metadata,
        identifier(), fk("consultation_id", "public.consultations.id"), fk("actor_id", "public.review_principals.id"),
        sa.Column("action", sa.Text, nullable=False), sa.Column("target_type", sa.Text, nullable=False),
        sa.Column("target_id", UUID(as_uuid=True), nullable=False), sa.Column("request_id", UUID(as_uuid=True), nullable=False),
        sa.Column("consultation_version", sa.BigInteger, nullable=False), timestamp(),
        sa.Column("safe_metadata", JSONB, nullable=False),
        sa.CheckConstraint("consultation_version >= 1 AND jsonb_typeof(safe_metadata)='object'", name="ck_audit_metadata"),
        sa.Index("ix_audit_order", "consultation_id", "created_at", "id"))


class MutationReceipt(V2Base):
    __table__ = sa.Table("mutation_receipts", V2Base.metadata,
        identifier(), sa.Column("consultation_id", UUID(as_uuid=True), sa.ForeignKey("public.consultations.id", ondelete="RESTRICT"), index=True),
        sa.Column("scope_key", UUID(as_uuid=True), nullable=False), fk("principal_id", "public.review_principals.id"),
        sa.Column("route_scope", sa.Text, nullable=False), sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False), sa.Column("result_ids", JSONB, nullable=False),
        sa.Column("resulting_version", sa.BigInteger, nullable=False), sa.Column("status_code", sa.Integer, nullable=False), timestamp(),
        sa.UniqueConstraint("scope_key", "principal_id", "route_scope", "idempotency_key", name="uq_receipt_intent"),
        sa.CheckConstraint("request_hash ~ '^[0-9a-f]{64}$' AND resulting_version >= 1 AND status_code BETWEEN 200 AND 599 AND length(route_scope)>0 AND idempotency_key ~ '^[ -~]{1,128}$' AND length(btrim(idempotency_key)) > 0 AND jsonb_typeof(result_ids)='object'", name="ck_receipt_values"))
