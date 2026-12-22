"""Explicitly registered pre-execution persistence; no V1 imports or behavior changes."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.database.models.v2.shared import V2Base, AuditEvent, identifier, fk

PROCESSING_TABLES = ("transcription_sources", "processing_runs", "processing_attempts")


def col(name, kind, *, nullable=False, default=None):
    return sa.Column(name, kind, nullable=nullable, server_default=default)


def check(name, sql):
    return sa.CheckConstraint(sql, name=name)


def scoped_fk(local, table, remote, name, **kwargs):
    return sa.ForeignKeyConstraint(local, [f"public.{table}.{c}" for c in remote],
                                   ondelete="RESTRICT", name=name, **kwargs)


class TranscriptionSource(V2Base):
    __table__ = sa.Table("transcription_sources", V2Base.metadata,
        identifier(), fk("consultation_id", "public.consultations.id"),
        col("storage_namespace", sa.String(32)), col("sha256", sa.String(64)),
        col("byte_length", sa.BigInteger), col("binding_origin", sa.String(128)),
        col("duration_ms", sa.BigInteger), col("duration_method", sa.String(128)),
        col("format_profile", sa.String(32)), col("sample_frames", sa.BigInteger),
        col("sample_rate_hz", sa.Integer), col("channels", sa.SmallInteger),
        col("sample_width_bytes", sa.SmallInteger), fk("created_by", "public.review_principals.id"),
        col("created_at", sa.DateTime(timezone=True), default=sa.text("clock_timestamp()")),
        sa.UniqueConstraint("consultation_id", name="uq_source_consultation"),
        sa.UniqueConstraint("id", "consultation_id", name="uq_source_scope"),
        check("ck_source_profile", "storage_namespace='verified-audio-v1' AND duration_method='pcm-wave-frames-v1' AND format_profile='riff-pcm-v1'"),
        check("ck_source_identity", "sha256 ~ '^[0-9a-f]{64}$' AND binding_origin ~ '^[A-Za-z0-9_.:-]{1,128}$'"),
        check("ck_source_measurement", "byte_length BETWEEN 1 AND 104857600 AND duration_ms BETWEEN 1 AND 1800000 AND sample_frames > 0 AND sample_rate_hz BETWEEN 8000 AND 192000 AND channels BETWEEN 1 AND 2 AND sample_width_bytes BETWEEN 1 AND 4 AND sample_frames::numeric * channels * sample_width_bytes < byte_length AND sample_frames::numeric * 1000 <= 1800000::numeric * sample_rate_hz AND duration_ms = ceil(sample_frames::numeric * 1000 / sample_rate_hz)"))


def captured_head(kind):
    return (col(f"input_{kind}_id", UUID(as_uuid=True), nullable=True),
        col(f"{kind}_kind", sa.String(16), default=kind),
        check(f"ck_run_{kind}_kind", f"{kind}_kind='{kind}'"),
        scoped_fk([f"input_{kind}_id", "consultation_id", f"{kind}_kind"], "artifact_revisions",
            ["id", "consultation_id", "kind"], f"fk_run_{kind}"),
        sa.Index(f"ix_run_{kind}", f"input_{kind}_id", "consultation_id", f"{kind}_kind"))


class ProcessingRun(V2Base):
    __table__ = sa.Table("processing_runs", V2Base.metadata,
        identifier(), fk("consultation_id", "public.consultations.id"),
        col("source_id", UUID(as_uuid=True)), fk("requested_by", "public.review_principals.id"),
        col("kind", sa.String(16), default="asr"),
        col("route_scope", sa.String(64), default="v2.transcription-intent.v1"),
        col("idempotency_key", sa.String(128)), col("request_hash", sa.String(64)),
        col("input_hash", sa.String(64)),
        col("request_hash_version", sa.String(64), default="acs-transcription-request-v1"),
        col("input_hash_version", sa.String(64), default="acs-transcription-input-v1"),
        col("options", JSONB), col("input_version", sa.BigInteger),
        *captured_head("transcript"), *captured_head("soap"), *captured_head("icd"),
        col("created_at", sa.DateTime(timezone=True)), col("intent_deadline_at", sa.DateTime(timezone=True)),
        col("max_attempts", sa.SmallInteger, default="3"),
        col("status", sa.String(32), default="running"), col("phase", sa.String(32), default="claimable"),
        col("attempt_count", sa.BigInteger, default="0"), col("active_attempt_id", UUID(as_uuid=True), nullable=True),
        col("retry_not_before", sa.DateTime(timezone=True), nullable=True),
        col("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested_by", UUID(as_uuid=True), sa.ForeignKey("public.review_principals.id", ondelete="RESTRICT"), index=True),
        col("finished_at", sa.DateTime(timezone=True), nullable=True), col("terminal_code", sa.String(64), nullable=True),
        sa.Column("terminal_receipt_id", UUID(as_uuid=True), sa.ForeignKey("public.mutation_receipts.id", ondelete="RESTRICT"), index=True),
        sa.Column("terminal_audit_id", UUID(as_uuid=True), sa.ForeignKey("public.audit_events.id", ondelete="RESTRICT"), index=True),
        col("terminal_consultation_version", sa.BigInteger, nullable=True),
        sa.UniqueConstraint("id", "consultation_id", name="uq_run_scope"),
        sa.UniqueConstraint("consultation_id", "requested_by", "kind", "idempotency_key", name="uq_run_request"),
        scoped_fk(["source_id", "consultation_id"], "transcription_sources", ["id", "consultation_id"], "fk_run_source"),
        scoped_fk(["active_attempt_id", "id", "consultation_id"], "processing_attempts", ["id", "run_id", "consultation_id"], "fk_run_active", use_alter=True),
        check("ck_run_request", "kind='asr' AND route_scope='v2.transcription-intent.v1' AND idempotency_key ~ '^[ -~]{1,128}$' AND length(btrim(idempotency_key))>0 AND request_hash ~ '^[0-9a-f]{64}$' AND input_hash ~ '^[0-9a-f]{64}$' AND request_hash_version='acs-transcription-request-v1' AND input_hash_version='acs-transcription-input-v1'"),
        check("ck_run_options", "jsonb_typeof(options)='object' AND octet_length(options::text)<=8192"),
        check("ck_run_budget", "input_version>=1 AND max_attempts=3 AND attempt_count BETWEEN 0 AND 3 AND intent_deadline_at=created_at + interval '600 seconds'"),
        check("ck_run_cancel", "(cancel_requested_at IS NULL)=(cancel_requested_by IS NULL)"),
        check("ck_run_finish_time", "(finished_at IS NULL OR finished_at>=created_at) AND (cancel_requested_at IS NULL OR cancel_requested_at>=created_at) AND (status<>'cancelled' OR cancel_requested_at IS NOT NULL) AND (cancel_requested_at IS NULL OR status IN ('running','cancelled'))"),
        check("ck_run_state", "(status='running' AND phase IN ('claimable','input_verification','input_verified','retry_wait','cancelling') AND finished_at IS NULL AND terminal_code IS NULL AND terminal_receipt_id IS NULL AND terminal_audit_id IS NULL AND terminal_consultation_version IS NULL) OR (status IN ('failed','cancelled','superseded') AND phase='terminal' AND finished_at IS NOT NULL AND terminal_code IS NOT NULL AND terminal_receipt_id IS NOT NULL AND terminal_audit_id IS NOT NULL AND terminal_consultation_version IS NOT NULL AND terminal_consultation_version>=1 AND active_attempt_id IS NULL AND retry_not_before IS NULL)"),
        check("ck_run_phase", "(active_attempt_id IS NOT NULL)=(phase IN ('input_verification','input_verified','cancelling')) AND (retry_not_before IS NOT NULL)=(phase='retry_wait') AND (phase<>'cancelling' OR cancel_requested_at IS NOT NULL)"),
        sa.Index("uq_processing_active", "consultation_id", unique=True, postgresql_where=sa.text("status = 'running'")),
        sa.Index("ix_run_source", "source_id", "consultation_id"),
        sa.Index("ix_run_active", "active_attempt_id", "id", "consultation_id"),
        sa.Index("ix_run_discovery", "phase", "retry_not_before", "created_at", "id"))


class ProcessingAttempt(V2Base):
    __table__ = sa.Table("processing_attempts", V2Base.metadata,
        identifier(), col("run_id", UUID(as_uuid=True)), fk("consultation_id", "public.consultations.id"),
        col("number", sa.BigInteger), fk("worker_principal_id", "public.review_principals.id"),
        col("worker_instance_id", UUID(as_uuid=True)), col("lease_token", UUID(as_uuid=True)),
        col("claimed_at", sa.DateTime(timezone=True)), col("hard_deadline_at", sa.DateTime(timezone=True)),
        col("state", sa.String(32)), col("lease_expires_at", sa.DateTime(timezone=True)),
        col("last_heartbeat_at", sa.DateTime(timezone=True)),
        col("input_verified_at", sa.DateTime(timezone=True), nullable=True),
        col("verified_input_hash", sa.String(64), nullable=True),
        col("finished_at", sa.DateTime(timezone=True), nullable=True), col("error_code", sa.String(64), nullable=True),
        scoped_fk(["run_id", "consultation_id"], "processing_runs", ["id", "consultation_id"], "fk_attempt_run"),
        sa.UniqueConstraint("run_id", "number", name="uq_attempt_number"),
        sa.UniqueConstraint("id", "run_id", "consultation_id", name="uq_attempt_scope"),
        check("ck_attempt_number", "number BETWEEN 1 AND 3"),
        check("ck_attempt_time", "claimed_at<=last_heartbeat_at AND last_heartbeat_at<lease_expires_at AND lease_expires_at<=hard_deadline_at AND hard_deadline_at<=claimed_at+interval '180 seconds'"),
        check("ck_attempt_verification", "(input_verified_at IS NULL)=(verified_input_hash IS NULL) AND (verified_input_hash IS NULL OR verified_input_hash ~ '^[0-9a-f]{64}$')"),
        check("ck_attempt_event_time", "(input_verified_at IS NULL OR (input_verified_at>=claimed_at AND input_verified_at<hard_deadline_at)) AND (finished_at IS NULL OR finished_at>=last_heartbeat_at)"),
        check("ck_attempt_state", "(state='leased' AND finished_at IS NULL AND error_code IS NULL) OR (state IN ('released_retry','expired','failed','cancelled','superseded') AND finished_at IS NOT NULL AND error_code IS NOT NULL)"),
        sa.Index("uq_attempt_open", "run_id", unique=True, postgresql_where=sa.text("finished_at IS NULL")),
        sa.Index("ix_attempt_run", "run_id", "consultation_id"),
        sa.Index("ix_attempt_expiry", "state", "lease_expires_at", "id"),
        sa.Index("ix_attempt_cleanup", "consultation_id", "finished_at", "id"))


# Prospective index on accepted immutable history. Existing rows are preflighted
# by the additive migration; accepted migrations and SHARED_TABLES stay unchanged.
sa.Index("uq_processing_cleanup", AuditEvent.__table__.c.target_id, unique=True,
    postgresql_where=sa.text("action = 'processing.attempt.cleanup_confirmed' AND target_type = 'processing_attempt'"))
