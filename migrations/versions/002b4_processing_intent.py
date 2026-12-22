"""Frozen additive pre-execution intent storage. No live model imports."""
from alembic import context, op
import sqlalchemy as sa

revision = "002b4_processing_intent"
down_revision = "002b2_transcript_segments"
branch_labels = None
depends_on = None

PREFLIGHT = """DO $$ BEGIN
  LOCK TABLE public.audit_events IN ACCESS EXCLUSIVE MODE;
  IF EXISTS (SELECT 1 FROM public.audit_events WHERE action LIKE 'processing.%') THEN
    RAISE EXCEPTION 'Reserved processing lifecycle history exists' USING ERRCODE='23514';
  END IF;
END $$"""

FUNCTIONS = (
    """CREATE FUNCTION public.acs_processing_source() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE aid uuid; binding jsonb;
    BEGIN
      SELECT audio_id INTO aid FROM public.consultations WHERE id=NEW.consultation_id FOR UPDATE;
      IF NOT FOUND THEN RAISE EXCEPTION 'Unknown source consultation' USING ERRCODE='23503'; END IF;
      binding := jsonb_build_object('audio_id',aid::text,'sha256',NEW.sha256,
        'byte_length',NEW.byte_length,'binding_origin',NEW.binding_origin);
      IF EXISTS (SELECT 1 FROM public.artifact_revisions WHERE consultation_id=NEW.consultation_id
        AND ((provenance->'audio_identity' IS NOT NULL AND provenance->'audio_identity'<>'null'::jsonb
          AND provenance->'audio_identity' IS DISTINCT FROM binding)
        OR (payload->>'transcript_storage'='segments-v1'
          AND ((payload->>'audio_duration_ms')::numeric IS DISTINCT FROM NEW.duration_ms::numeric
            OR provenance->>'duration_method' IS DISTINCT FROM NEW.duration_method)))) THEN
        RAISE EXCEPTION 'Source contradicts revision evidence' USING ERRCODE='23514';
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_processing_revision_source() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE s public.transcription_sources%ROWTYPE; aid uuid; binding jsonb;
    BEGIN
      SELECT audio_id INTO aid FROM public.consultations WHERE id=NEW.consultation_id FOR UPDATE;
      SELECT * INTO s FROM public.transcription_sources WHERE consultation_id=NEW.consultation_id;
      IF NOT FOUND THEN RETURN NEW; END IF;
      binding := jsonb_build_object('audio_id',aid::text,'sha256',s.sha256,
        'byte_length',s.byte_length,'binding_origin',s.binding_origin);
      IF NEW.provenance->'audio_identity' IS DISTINCT FROM binding OR
        (NEW.payload->>'transcript_storage'='segments-v1' AND
         ((NEW.payload->>'audio_duration_ms')::numeric IS DISTINCT FROM s.duration_ms::numeric
           OR NEW.provenance->>'duration_method' IS DISTINCT FROM s.duration_method)) THEN
        RAISE EXCEPTION 'Revision contradicts retained source' USING ERRCODE='23514';
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_processing_run_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE c public.consultations%ROWTYPE;
    BEGIN
      SELECT * INTO c FROM public.consultations WHERE id=NEW.consultation_id FOR UPDATE;
      IF TG_OP='INSERT' THEN
        IF NEW.status<>'running' OR NEW.phase<>'claimable' OR NEW.attempt_count<>0
          OR NEW.created_at>clock_timestamp()
          OR NEW.cancel_requested_at IS NOT NULL OR NEW.input_version<>c.version
          OR (NEW.input_transcript_id,NEW.input_soap_id,NEW.input_icd_id) IS DISTINCT FROM
             (c.transcript_head_id,c.soap_head_id,c.icd_head_id) THEN
          RAISE EXCEPTION 'Invalid intent admission' USING ERRCODE='23514';
        END IF;
      ELSE
        IF OLD.status<>'running' OR
          (to_jsonb(NEW)-ARRAY['status','phase','attempt_count','active_attempt_id','retry_not_before',
            'cancel_requested_at','cancel_requested_by','finished_at','terminal_code','terminal_receipt_id',
            'terminal_audit_id','terminal_consultation_version']) IS DISTINCT FROM
          (to_jsonb(OLD)-ARRAY['status','phase','attempt_count','active_attempt_id','retry_not_before',
            'cancel_requested_at','cancel_requested_by','finished_at','terminal_code','terminal_receipt_id',
            'terminal_audit_id','terminal_consultation_version']) OR
          NEW.attempt_count<OLD.attempt_count OR NEW.attempt_count>OLD.attempt_count+1 OR
          (OLD.cancel_requested_at IS NOT NULL AND (NEW.cancel_requested_at,NEW.cancel_requested_by)
            IS DISTINCT FROM (OLD.cancel_requested_at,OLD.cancel_requested_by)) THEN
          RAISE EXCEPTION 'Immutable intent or illegal transition' USING ERRCODE='23514';
        END IF;
        IF NEW.phase IS DISTINCT FROM OLD.phase AND NOT (
          (OLD.phase IN ('claimable','retry_wait') AND NEW.phase IN ('input_verification','terminal')) OR
          (OLD.phase='input_verification' AND NEW.phase IN ('input_verified','retry_wait','cancelling','terminal')) OR
          (OLD.phase='input_verified' AND NEW.phase IN ('retry_wait','cancelling','terminal')) OR
          (OLD.phase='cancelling' AND NEW.phase='terminal')) THEN
          RAISE EXCEPTION 'Illegal intent phase' USING ERRCODE='23514';
        END IF;
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_processing_attempt_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE r public.processing_runs%ROWTYPE; t timestamptz;
    BEGIN
      PERFORM 1 FROM public.consultations WHERE id=NEW.consultation_id FOR UPDATE;
      SELECT * INTO r FROM public.processing_runs WHERE id=NEW.run_id AND consultation_id=NEW.consultation_id FOR UPDATE;
      t:=clock_timestamp();
      IF TG_OP='INSERT' THEN
        IF r.status IS DISTINCT FROM 'running' OR r.phase NOT IN ('claimable','retry_wait') OR
          r.cancel_requested_at IS NOT NULL OR r.attempt_count>=r.max_attempts OR
          NEW.number<>r.attempt_count+1 OR NEW.state<>'leased' OR NEW.input_verified_at IS NOT NULL OR
          NEW.claimed_at>t OR NEW.claimed_at<r.created_at OR NEW.last_heartbeat_at<>NEW.claimed_at OR
          NEW.lease_expires_at>least(NEW.claimed_at+interval '120 seconds',NEW.hard_deadline_at) OR
          NEW.hard_deadline_at<>least(NEW.claimed_at+interval '180 seconds',r.intent_deadline_at) OR
          NEW.hard_deadline_at>r.intent_deadline_at OR NEW.lease_expires_at<=t OR
          r.intent_deadline_at<=t OR (r.retry_not_before IS NOT NULL AND r.retry_not_before>t) OR
          EXISTS (SELECT 1 FROM public.processing_attempts a WHERE a.consultation_id=NEW.consultation_id
            AND a.finished_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM public.audit_events e
              WHERE e.target_id=a.id AND e.target_type='processing_attempt'
                AND e.action='processing.attempt.cleanup_confirmed')) THEN
          RAISE EXCEPTION 'Ineligible processing claim' USING ERRCODE='23514';
        END IF;
      ELSE
        IF OLD.finished_at IS NOT NULL OR
          (to_jsonb(NEW)-ARRAY['state','lease_expires_at','last_heartbeat_at','input_verified_at',
            'verified_input_hash','finished_at','error_code']) IS DISTINCT FROM
          (to_jsonb(OLD)-ARRAY['state','lease_expires_at','last_heartbeat_at','input_verified_at',
            'verified_input_hash','finished_at','error_code']) OR
          NEW.last_heartbeat_at<OLD.last_heartbeat_at OR NEW.lease_expires_at<OLD.lease_expires_at OR
          (OLD.input_verified_at IS NOT NULL AND (NEW.input_verified_at,NEW.verified_input_hash)
            IS DISTINCT FROM (OLD.input_verified_at,OLD.verified_input_hash)) THEN
          RAISE EXCEPTION 'Immutable attempt or nonmonotonic lease' USING ERRCODE='23514';
        END IF;
        IF NEW.state='leased' AND (OLD.lease_expires_at<=t OR r.status<>'running' OR
          r.active_attempt_id IS DISTINCT FROM OLD.id OR r.cancel_requested_at IS NOT NULL OR
          t<OLD.last_heartbeat_at OR NEW.last_heartbeat_at>t OR NEW.input_verified_at>t OR
          NEW.lease_expires_at>least(t+interval '120 seconds',OLD.hard_deadline_at)) THEN
          RAISE EXCEPTION 'Expired or cancelled processing lease' USING ERRCODE='23514';
        END IF;
        IF NEW.state<>'leased' AND (NEW.lease_expires_at,NEW.last_heartbeat_at,
            NEW.input_verified_at,NEW.verified_input_hash) IS DISTINCT FROM
            (OLD.lease_expires_at,OLD.last_heartbeat_at,OLD.input_verified_at,OLD.verified_input_hash) THEN
          RAISE EXCEPTION 'Closing attempt cannot rewrite lease evidence' USING ERRCODE='23514';
        END IF;
      END IF;
      IF NEW.verified_input_hash IS NOT NULL AND NEW.verified_input_hash<>r.input_hash THEN
        RAISE EXCEPTION 'Verified input mismatch' USING ERRCODE='23514';
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_processing_consistent() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE rid uuid; r public.processing_runs%ROWTYPE; v_attempt public.processing_attempts%ROWTYPE;
      n bigint; open_count bigint; max_number bigint; receipt public.mutation_receipts%ROWTYPE;
      event public.audit_events%ROWTYPE; expected_status integer;
    BEGIN
      IF TG_TABLE_NAME='processing_runs' THEN rid:=NEW.id; ELSE rid:=NEW.run_id; END IF;
      SELECT pr.* INTO r FROM public.processing_runs AS pr WHERE pr.id=rid;
      SELECT count(*),count(*) FILTER (WHERE pa.finished_at IS NULL),coalesce(max(pa.number),0)
        INTO n,open_count,max_number FROM public.processing_attempts AS pa WHERE pa.run_id=rid;
      IF n<>r.attempt_count OR max_number<>n OR open_count<>(CASE WHEN r.active_attempt_id IS NULL THEN 0 ELSE 1 END) THEN
        RAISE EXCEPTION 'Incomplete processing attempt set' USING ERRCODE='23514';
      END IF;
      IF r.status='running' AND r.cancel_requested_at IS NOT NULL AND r.phase<>'cancelling' THEN
        RAISE EXCEPTION 'Incomplete processing cancellation' USING ERRCODE='23514';
      END IF;
      IF (r.phase='claimable' AND n<>0) OR EXISTS (
        SELECT 1 FROM public.processing_attempts a WHERE a.run_id=rid AND a.state='released_retry'
          AND NOT EXISTS (SELECT 1 FROM public.audit_events e WHERE e.target_id=a.id
            AND e.target_type='processing_attempt' AND e.action='processing.attempt.cleanup_confirmed')) THEN
        RAISE EXCEPTION 'Unconfirmed retry cleanup' USING ERRCODE='23514';
      END IF;
      IF r.phase='retry_wait' THEN
        SELECT pa.* INTO v_attempt FROM public.processing_attempts AS pa WHERE pa.run_id=rid AND pa.number=n;
        IF NOT FOUND OR n>=r.max_attempts OR v_attempt.state<>'released_retry' OR
          r.retry_not_before IS DISTINCT FROM v_attempt.finished_at +
            (CASE WHEN n=1 THEN interval '5 seconds' ELSE interval '30 seconds' END) OR
          r.retry_not_before>=r.intent_deadline_at THEN
          RAISE EXCEPTION 'Invalid processing retry budget' USING ERRCODE='23514';
        END IF;
      END IF;
      IF r.active_attempt_id IS NOT NULL THEN
        SELECT pa.* INTO v_attempt FROM public.processing_attempts AS pa WHERE pa.id=r.active_attempt_id AND pa.run_id=r.id;
        IF NOT FOUND OR v_attempt.finished_at IS NOT NULL OR v_attempt.hard_deadline_at>r.intent_deadline_at OR
          (r.phase='input_verified' AND v_attempt.input_verified_at IS NULL) OR
          (r.phase='input_verification' AND v_attempt.input_verified_at IS NOT NULL) THEN
          RAISE EXCEPTION 'Invalid active processing attempt' USING ERRCODE='23514';
        END IF;
      END IF;
      IF r.status<>'running' THEN
        expected_status:=CASE r.terminal_code
          WHEN 'CANCELLED' THEN 409 WHEN 'INPUT_SUPERSEDED' THEN 409
          WHEN 'SOURCE_MISSING' THEN 409 WHEN 'SOURCE_CHANGED' THEN 409
          WHEN 'SOURCE_BINDING_MISMATCH' THEN 409 WHEN 'SOURCE_UNREADABLE' THEN 503
          WHEN 'EMPTY_AUDIO' THEN 422 WHEN 'MALFORMED_AUDIO' THEN 422
          WHEN 'UNSUPPORTED_AUDIO' THEN 415 WHEN 'INPUT_TOO_LARGE' THEN 413
          WHEN 'AUDIO_TOO_LONG' THEN 413 WHEN 'PLATFORM_UNSUPPORTED' THEN 503
          WHEN 'CLEANUP_FAILED' THEN 503 WHEN 'RETRY_EXHAUSTED' THEN 503
          WHEN 'WORKER_LOST' THEN 503 WHEN 'DEADLINE_EXCEEDED' THEN 504
          WHEN 'AUTHORITY_REVOKED' THEN 403 ELSE NULL END;
        SELECT mr.* INTO receipt FROM public.mutation_receipts AS mr WHERE mr.id=r.terminal_receipt_id;
        SELECT ev.* INTO event FROM public.audit_events AS ev WHERE ev.id=r.terminal_audit_id;
        IF receipt.id IS NULL OR event.id IS NULL OR
          (receipt.consultation_id,receipt.scope_key,receipt.principal_id,receipt.route_scope,
            receipt.idempotency_key,receipt.request_hash,receipt.resulting_version) IS DISTINCT FROM
          (r.consultation_id,r.consultation_id,r.requested_by,r.route_scope,
            r.idempotency_key,r.request_hash,r.terminal_consultation_version) OR
          receipt.result_ids IS DISTINCT FROM jsonb_build_object('run_id',r.id::text) OR
          (event.consultation_id,event.target_type,event.target_id,event.consultation_version)
            IS DISTINCT FROM (r.consultation_id,'processing_run'::text,r.id,r.terminal_consultation_version) OR
          event.action IS DISTINCT FROM 'processing.'||r.status OR expected_status IS NULL OR
          receipt.status_code IS DISTINCT FROM expected_status OR
          (r.status='cancelled') IS DISTINCT FROM (r.terminal_code='CANCELLED') OR
          (r.status='superseded') IS DISTINCT FROM (r.terminal_code='INPUT_SUPERSEDED') THEN
          RAISE EXCEPTION 'Incomplete terminal processing history' USING ERRCODE='23514';
        END IF;
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_processing_cleanup() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE a public.processing_attempts%ROWTYPE;
    BEGIN
      IF NEW.action NOT LIKE 'processing.%' THEN RETURN NEW; END IF;
      IF NEW.action<>'processing.attempt.cleanup_confirmed' THEN
        IF NEW.safe_metadata<>'{}'::jsonb OR NOT (
          (NEW.action IN ('processing.admitted','processing.retry_wait','processing.cancel_requested',
            'processing.failed','processing.cancelled','processing.superseded') AND
           NEW.target_type='processing_run' AND EXISTS (SELECT 1 FROM public.processing_runs
             WHERE id=NEW.target_id AND consultation_id=NEW.consultation_id)) OR
          (NEW.action IN ('processing.claimed','processing.input_verified') AND
           NEW.target_type='processing_attempt' AND EXISTS (SELECT 1 FROM public.processing_attempts
             WHERE id=NEW.target_id AND consultation_id=NEW.consultation_id))) THEN
          RAISE EXCEPTION 'Invalid processing lifecycle audit' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
      END IF;
      SELECT * INTO a FROM public.processing_attempts WHERE id=NEW.target_id;
      IF NOT FOUND OR NEW.target_type<>'processing_attempt' OR a.consultation_id<>NEW.consultation_id
        OR a.finished_at IS NULL OR NEW.safe_metadata-'proof'<>'{}'::jsonb
        OR NEW.safe_metadata->>'proof' NOT IN ('owner_cleanup','supervised_stop','host_boot_ended')
        OR NEW.safe_metadata->>'proof' IS NULL THEN
        RAISE EXCEPTION 'Invalid processing cleanup confirmation' USING ERRCODE='23514';
      END IF;
      RETURN NEW;
    END $$""",
)

TRIGGERS = (
    "CREATE TRIGGER processing_source BEFORE INSERT ON public.transcription_sources FOR EACH ROW EXECUTE FUNCTION public.acs_processing_source()",
    "CREATE TRIGGER processing_revision_source BEFORE INSERT ON public.artifact_revisions FOR EACH ROW EXECUTE FUNCTION public.acs_processing_revision_source()",
    "CREATE TRIGGER processing_run_guard BEFORE INSERT OR UPDATE ON public.processing_runs FOR EACH ROW EXECUTE FUNCTION public.acs_processing_run_guard()",
    "CREATE TRIGGER processing_attempt_guard BEFORE INSERT OR UPDATE ON public.processing_attempts FOR EACH ROW EXECUTE FUNCTION public.acs_processing_attempt_guard()",
    "CREATE TRIGGER processing_cleanup BEFORE INSERT ON public.audit_events FOR EACH ROW EXECUTE FUNCTION public.acs_processing_cleanup()",
    *(f"CREATE CONSTRAINT TRIGGER processing_consistent AFTER INSERT OR UPDATE ON public.{table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.acs_processing_consistent()"
      for table in ("processing_runs", "processing_attempts")),
    *(f"CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON public.transcription_sources FOR EACH ROW EXECUTE FUNCTION public.acs_shared_immutable()" for _ in (0,)),
    *(f"CREATE TRIGGER immutable_processing_delete BEFORE DELETE ON public.{table} FOR EACH ROW EXECUTE FUNCTION public.acs_shared_immutable()"
      for table in ("processing_runs", "processing_attempts")),
    *(f"CREATE TRIGGER immutable_processing_truncate BEFORE TRUNCATE ON public.{table} FOR EACH STATEMENT EXECUTE FUNCTION public.acs_shared_immutable()"
      for table in ("transcription_sources", "processing_runs", "processing_attempts")),
)


def upgrade():
    op.execute(PREFLIGHT)
    for sql in DDL + FUNCTIONS + TRIGGERS:
        op.execute(sql)


def downgrade():
    if context.is_offline_mode():
        raise RuntimeError("Processing downgrade requires online empty-storage verification.")
    bind = op.get_bind()
    bind.execute(sa.text("LOCK TABLE public.transcription_sources, public.processing_runs, public.processing_attempts, public.audit_events IN ACCESS EXCLUSIVE MODE"))
    if bind.scalar(sa.text("""SELECT EXISTS(SELECT 1 FROM public.transcription_sources)
      OR EXISTS(SELECT 1 FROM public.processing_runs) OR EXISTS(SELECT 1 FROM public.processing_attempts)
      OR EXISTS(SELECT 1 FROM public.audit_events WHERE action LIKE 'processing.%')""")):
        raise RuntimeError("Populated processing downgrade refused.")
    op.execute("DROP TRIGGER processing_cleanup ON public.audit_events")
    op.execute("DROP TRIGGER processing_revision_source ON public.artifact_revisions")
    op.execute("DROP INDEX public.uq_processing_cleanup")
    op.execute("ALTER TABLE public.processing_runs DROP CONSTRAINT fk_run_active")
    for name in ("processing_attempts", "processing_runs", "transcription_sources"):
        op.drop_table(name, schema="public")
    for name in ("cleanup", "consistent", "attempt_guard", "run_guard", "revision_source", "source"):
        op.execute(f"DROP FUNCTION public.acs_processing_{name}()")

DDL = (
    """CREATE TABLE public.transcription_sources (
	id UUID NOT NULL,
	consultation_id UUID NOT NULL,
	storage_namespace VARCHAR(32) NOT NULL,
	sha256 VARCHAR(64) NOT NULL,
	byte_length BIGINT NOT NULL,
	binding_origin VARCHAR(128) NOT NULL,
	duration_ms BIGINT NOT NULL,
	duration_method VARCHAR(128) NOT NULL,
	format_profile VARCHAR(32) NOT NULL,
	sample_frames BIGINT NOT NULL,
	sample_rate_hz INTEGER NOT NULL,
	channels SMALLINT NOT NULL,
	sample_width_bytes SMALLINT NOT NULL,
	created_by UUID NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_source_consultation UNIQUE (consultation_id),
	CONSTRAINT uq_source_scope UNIQUE (id, consultation_id),
	CONSTRAINT ck_source_profile CHECK (storage_namespace='verified-audio-v1' AND duration_method='pcm-wave-frames-v1' AND format_profile='riff-pcm-v1'),
	CONSTRAINT ck_source_identity CHECK (sha256 ~ '^[0-9a-f]{64}$' AND binding_origin ~ '^[A-Za-z0-9_.:-]{1,128}$'),
	CONSTRAINT ck_source_measurement CHECK (byte_length BETWEEN 1 AND 104857600 AND duration_ms BETWEEN 1 AND 1800000 AND sample_frames > 0 AND sample_rate_hz BETWEEN 8000 AND 192000 AND channels BETWEEN 1 AND 2 AND sample_width_bytes BETWEEN 1 AND 4 AND sample_frames::numeric * channels * sample_width_bytes < byte_length AND sample_frames::numeric * 1000 <= 1800000::numeric * sample_rate_hz AND duration_ms = ceil(sample_frames::numeric * 1000 / sample_rate_hz)),
	FOREIGN KEY(consultation_id) REFERENCES public.consultations (id) ON DELETE RESTRICT,
	FOREIGN KEY(created_by) REFERENCES public.review_principals (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE public.processing_runs (
	id UUID NOT NULL,
	consultation_id UUID NOT NULL,
	source_id UUID NOT NULL,
	requested_by UUID NOT NULL,
	kind VARCHAR(16) DEFAULT 'asr' NOT NULL,
	route_scope VARCHAR(64) DEFAULT 'v2.transcription-intent.v1' NOT NULL,
	idempotency_key VARCHAR(128) NOT NULL,
	request_hash VARCHAR(64) NOT NULL,
	input_hash VARCHAR(64) NOT NULL,
	request_hash_version VARCHAR(64) DEFAULT 'acs-transcription-request-v1' NOT NULL,
	input_hash_version VARCHAR(64) DEFAULT 'acs-transcription-input-v1' NOT NULL,
	options JSONB NOT NULL,
	input_version BIGINT NOT NULL,
	input_transcript_id UUID,
	transcript_kind VARCHAR(16) DEFAULT 'transcript' NOT NULL,
	input_soap_id UUID,
	soap_kind VARCHAR(16) DEFAULT 'soap' NOT NULL,
	input_icd_id UUID,
	icd_kind VARCHAR(16) DEFAULT 'icd' NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	intent_deadline_at TIMESTAMP WITH TIME ZONE NOT NULL,
	max_attempts SMALLINT DEFAULT '3' NOT NULL,
	status VARCHAR(32) DEFAULT 'running' NOT NULL,
	phase VARCHAR(32) DEFAULT 'claimable' NOT NULL,
	attempt_count BIGINT DEFAULT '0' NOT NULL,
	active_attempt_id UUID,
	retry_not_before TIMESTAMP WITH TIME ZONE,
	cancel_requested_at TIMESTAMP WITH TIME ZONE,
	cancel_requested_by UUID,
	finished_at TIMESTAMP WITH TIME ZONE,
	terminal_code VARCHAR(64),
	terminal_receipt_id UUID,
	terminal_audit_id UUID,
	terminal_consultation_version BIGINT,
	PRIMARY KEY (id),
	CONSTRAINT ck_run_transcript_kind CHECK (transcript_kind='transcript'),
	CONSTRAINT fk_run_transcript FOREIGN KEY(input_transcript_id, consultation_id, transcript_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT,
	CONSTRAINT ck_run_soap_kind CHECK (soap_kind='soap'),
	CONSTRAINT fk_run_soap FOREIGN KEY(input_soap_id, consultation_id, soap_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT,
	CONSTRAINT ck_run_icd_kind CHECK (icd_kind='icd'),
	CONSTRAINT fk_run_icd FOREIGN KEY(input_icd_id, consultation_id, icd_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT,
	CONSTRAINT uq_run_scope UNIQUE (id, consultation_id),
	CONSTRAINT uq_run_request UNIQUE (consultation_id, requested_by, kind, idempotency_key),
	CONSTRAINT fk_run_source FOREIGN KEY(source_id, consultation_id) REFERENCES public.transcription_sources (id, consultation_id) ON DELETE RESTRICT,
	CONSTRAINT ck_run_request CHECK (kind='asr' AND route_scope='v2.transcription-intent.v1' AND idempotency_key ~ '^[ -~]{1,128}$' AND length(btrim(idempotency_key))>0 AND request_hash ~ '^[0-9a-f]{64}$' AND input_hash ~ '^[0-9a-f]{64}$' AND request_hash_version='acs-transcription-request-v1' AND input_hash_version='acs-transcription-input-v1'),
	CONSTRAINT ck_run_options CHECK (jsonb_typeof(options)='object' AND octet_length(options::text)<=8192),
	CONSTRAINT ck_run_budget CHECK (input_version>=1 AND max_attempts=3 AND attempt_count BETWEEN 0 AND 3 AND intent_deadline_at=created_at + interval '600 seconds'),
	CONSTRAINT ck_run_cancel CHECK ((cancel_requested_at IS NULL)=(cancel_requested_by IS NULL)),
	CONSTRAINT ck_run_finish_time CHECK ((finished_at IS NULL OR finished_at>=created_at) AND (cancel_requested_at IS NULL OR cancel_requested_at>=created_at) AND (status<>'cancelled' OR cancel_requested_at IS NOT NULL) AND (cancel_requested_at IS NULL OR status IN ('running','cancelled'))),
	CONSTRAINT ck_run_state CHECK ((status='running' AND phase IN ('claimable','input_verification','input_verified','retry_wait','cancelling') AND finished_at IS NULL AND terminal_code IS NULL AND terminal_receipt_id IS NULL AND terminal_audit_id IS NULL AND terminal_consultation_version IS NULL) OR (status IN ('failed','cancelled','superseded') AND phase='terminal' AND finished_at IS NOT NULL AND terminal_code IS NOT NULL AND terminal_receipt_id IS NOT NULL AND terminal_audit_id IS NOT NULL AND terminal_consultation_version IS NOT NULL AND terminal_consultation_version>=1 AND active_attempt_id IS NULL AND retry_not_before IS NULL)),
	CONSTRAINT ck_run_phase CHECK ((active_attempt_id IS NOT NULL)=(phase IN ('input_verification','input_verified','cancelling')) AND (retry_not_before IS NOT NULL)=(phase='retry_wait') AND (phase<>'cancelling' OR cancel_requested_at IS NOT NULL)),
	FOREIGN KEY(consultation_id) REFERENCES public.consultations (id) ON DELETE RESTRICT,
	FOREIGN KEY(requested_by) REFERENCES public.review_principals (id) ON DELETE RESTRICT,
	FOREIGN KEY(cancel_requested_by) REFERENCES public.review_principals (id) ON DELETE RESTRICT,
	FOREIGN KEY(terminal_receipt_id) REFERENCES public.mutation_receipts (id) ON DELETE RESTRICT,
	FOREIGN KEY(terminal_audit_id) REFERENCES public.audit_events (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE public.processing_attempts (
	id UUID NOT NULL,
	run_id UUID NOT NULL,
	consultation_id UUID NOT NULL,
	number BIGINT NOT NULL,
	worker_principal_id UUID NOT NULL,
	worker_instance_id UUID NOT NULL,
	lease_token UUID NOT NULL,
	claimed_at TIMESTAMP WITH TIME ZONE NOT NULL,
	hard_deadline_at TIMESTAMP WITH TIME ZONE NOT NULL,
	state VARCHAR(32) NOT NULL,
	lease_expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
	last_heartbeat_at TIMESTAMP WITH TIME ZONE NOT NULL,
	input_verified_at TIMESTAMP WITH TIME ZONE,
	verified_input_hash VARCHAR(64),
	finished_at TIMESTAMP WITH TIME ZONE,
	error_code VARCHAR(64),
	PRIMARY KEY (id),
	CONSTRAINT fk_attempt_run FOREIGN KEY(run_id, consultation_id) REFERENCES public.processing_runs (id, consultation_id) ON DELETE RESTRICT,
	CONSTRAINT uq_attempt_number UNIQUE (run_id, number),
	CONSTRAINT uq_attempt_scope UNIQUE (id, run_id, consultation_id),
	CONSTRAINT ck_attempt_number CHECK (number BETWEEN 1 AND 3),
	CONSTRAINT ck_attempt_time CHECK (claimed_at<=last_heartbeat_at AND last_heartbeat_at<lease_expires_at AND lease_expires_at<=hard_deadline_at AND hard_deadline_at<=claimed_at+interval '180 seconds'),
	CONSTRAINT ck_attempt_verification CHECK ((input_verified_at IS NULL)=(verified_input_hash IS NULL) AND (verified_input_hash IS NULL OR verified_input_hash ~ '^[0-9a-f]{64}$')),
	CONSTRAINT ck_attempt_event_time CHECK ((input_verified_at IS NULL OR (input_verified_at>=claimed_at AND input_verified_at<hard_deadline_at)) AND (finished_at IS NULL OR finished_at>=last_heartbeat_at)),
	CONSTRAINT ck_attempt_state CHECK ((state='leased' AND finished_at IS NULL AND error_code IS NULL) OR (state IN ('released_retry','expired','failed','cancelled','superseded') AND finished_at IS NOT NULL AND error_code IS NOT NULL)),
	FOREIGN KEY(consultation_id) REFERENCES public.consultations (id) ON DELETE RESTRICT,
	FOREIGN KEY(worker_principal_id) REFERENCES public.review_principals (id) ON DELETE RESTRICT
)""",
    """CREATE INDEX ix_public_transcription_sources_consultation_id ON public.transcription_sources (consultation_id)""",
    """CREATE INDEX ix_public_transcription_sources_created_by ON public.transcription_sources (created_by)""",
    """CREATE INDEX ix_public_processing_runs_cancel_requested_by ON public.processing_runs (cancel_requested_by)""",
    """CREATE INDEX ix_public_processing_runs_consultation_id ON public.processing_runs (consultation_id)""",
    """CREATE INDEX ix_public_processing_runs_requested_by ON public.processing_runs (requested_by)""",
    """CREATE INDEX ix_public_processing_runs_terminal_audit_id ON public.processing_runs (terminal_audit_id)""",
    """CREATE INDEX ix_public_processing_runs_terminal_receipt_id ON public.processing_runs (terminal_receipt_id)""",
    """CREATE INDEX ix_run_active ON public.processing_runs (active_attempt_id, id, consultation_id)""",
    """CREATE INDEX ix_run_discovery ON public.processing_runs (phase, retry_not_before, created_at, id)""",
    """CREATE INDEX ix_run_icd ON public.processing_runs (input_icd_id, consultation_id, icd_kind)""",
    """CREATE INDEX ix_run_soap ON public.processing_runs (input_soap_id, consultation_id, soap_kind)""",
    """CREATE INDEX ix_run_source ON public.processing_runs (source_id, consultation_id)""",
    """CREATE INDEX ix_run_transcript ON public.processing_runs (input_transcript_id, consultation_id, transcript_kind)""",
    """CREATE UNIQUE INDEX uq_processing_active ON public.processing_runs (consultation_id) WHERE status = 'running'""",
    """CREATE INDEX ix_attempt_cleanup ON public.processing_attempts (consultation_id, finished_at, id)""",
    """CREATE INDEX ix_attempt_expiry ON public.processing_attempts (state, lease_expires_at, id)""",
    """CREATE INDEX ix_attempt_run ON public.processing_attempts (run_id, consultation_id)""",
    """CREATE INDEX ix_public_processing_attempts_consultation_id ON public.processing_attempts (consultation_id)""",
    """CREATE INDEX ix_public_processing_attempts_worker_principal_id ON public.processing_attempts (worker_principal_id)""",
    """CREATE UNIQUE INDEX uq_attempt_open ON public.processing_attempts (run_id) WHERE finished_at IS NULL""",
    """ALTER TABLE public.processing_runs ADD CONSTRAINT fk_run_active FOREIGN KEY(active_attempt_id, id, consultation_id) REFERENCES public.processing_attempts (id, run_id, consultation_id) ON DELETE RESTRICT""",
    """CREATE UNIQUE INDEX uq_processing_cleanup ON public.audit_events (target_id) WHERE action = 'processing.attempt.cleanup_confirmed' AND target_type = 'processing_attempt'""",
)
