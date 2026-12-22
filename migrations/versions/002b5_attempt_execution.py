"""Frozen fake-execution lifecycle extension. Accepted revisions remain untouched."""
from alembic import context,op
import sqlalchemy as sa
from migrations.diagnostics import PopulatedExecutionDowngrade, mark_statement

revision='002b5_attempt_execution'
down_revision='002b4_processing_intent'
branch_labels=None
depends_on=None

EXECUTION_FUNCTION = """CREATE FUNCTION public.acs_execution_guard_v5() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_run public.processing_runs%ROWTYPE; v_attempt public.processing_attempts%ROWTYPE;
  v_consult public.consultations%ROWTYPE; v_time timestamptz; v_limit record; v_option record;
BEGIN
  SELECT pc.* INTO v_consult FROM public.consultations AS pc WHERE pc.id=NEW.consultation_id FOR UPDATE;
  SELECT pr.* INTO v_run FROM public.processing_runs AS pr WHERE pr.id=NEW.run_id AND pr.consultation_id=NEW.consultation_id FOR UPDATE;
  SELECT pa.* INTO v_attempt FROM public.processing_attempts AS pa WHERE pa.id=NEW.attempt_id
    AND pa.run_id=NEW.run_id AND pa.consultation_id=NEW.consultation_id FOR UPDATE;
  v_time:=clock_timestamp();
  IF v_run.id IS NULL OR v_attempt.id IS NULL OR v_run.status<>'running'
    OR v_run.active_attempt_id IS DISTINCT FROM NEW.attempt_id OR v_attempt.state<>'leased'
    OR v_attempt.finished_at IS NOT NULL OR v_run.cancel_requested_at IS NOT NULL
    OR v_attempt.lease_expires_at<=v_time OR v_attempt.hard_deadline_at<=v_time
    OR v_run.intent_deadline_at<=v_time OR v_time<v_attempt.last_heartbeat_at
    OR v_attempt.input_verified_at IS NULL OR v_attempt.verified_input_hash<>v_run.input_hash
    OR NEW.source_id<>v_run.source_id OR NEW.input_hash<>v_run.input_hash
    OR v_consult.version<>v_run.input_version OR
      (v_consult.transcript_head_id,v_consult.soap_head_id,v_consult.icd_head_id) IS DISTINCT FROM
      (v_run.input_transcript_id,v_run.input_soap_id,v_run.input_icd_id) THEN
    RAISE EXCEPTION 'Invalid execution scope or expired authority' USING ERRCODE='23514';
  END IF;
  IF TG_OP='INSERT' THEN
    IF v_run.phase<>'input_verified' OR NEW.started_at>v_time OR NEW.started_at<v_attempt.input_verified_at
      OR NEW.result_recorded_at IS NOT NULL OR NEW.candidate_content_hash IS NOT NULL
      OR NEW.candidate_binding_hash IS NOT NULL THEN
      RAISE EXCEPTION 'Invalid execution start' USING ERRCODE='23514';
    END IF;
  ELSE
    IF v_run.phase<>'executing' OR OLD.result_recorded_at IS NOT NULL OR NEW.result_recorded_at IS NULL
      OR NEW.result_recorded_at>v_time OR NEW.result_recorded_at<OLD.started_at OR
      (to_jsonb(NEW)-ARRAY['result_recorded_at','candidate_content_hash','candidate_binding_hash']) IS DISTINCT FROM
      (to_jsonb(OLD)-ARRAY['result_recorded_at','candidate_content_hash','candidate_binding_hash']) THEN
      RAISE EXCEPTION 'Immutable execution metadata' USING ERRCODE='23514';
    END IF;
  END IF;
  IF jsonb_typeof(NEW.runtime_profile) IS DISTINCT FROM 'object' OR
    NOT (NEW.runtime_profile ?& ARRAY['profile_version','adapter_version','provider','package_version','model',
      'model_digest','configuration','worker_code_sha256','limits_profile','limits']) OR
    NEW.runtime_profile-ARRAY['profile_version','adapter_version','provider','package_version','model',
      'model_digest','configuration','worker_code_sha256','limits_profile','limits']<>'{}'::jsonb OR
    NEW.runtime_profile->>'profile_version' IS DISTINCT FROM 'fake-v1' OR
    NEW.runtime_profile->>'adapter_version' IS DISTINCT FROM 'fake-adapter-v1' OR
    NEW.runtime_profile->>'provider' IS DISTINCT FROM 'fake-asr' OR
    NEW.runtime_profile->>'package_version' IS DISTINCT FROM 'builtin-fake-v1' OR
    NEW.runtime_profile->>'limits_profile' IS DISTINCT FROM 'fake-asr-stream-v1' OR
    NEW.runtime_profile->'model_digest' IS DISTINCT FROM 'null'::jsonb OR
    coalesce(NEW.runtime_profile->>'worker_code_sha256','') !~ '^[0-9a-f]{64}$' OR
    coalesce(NEW.runtime_profile->>'model','') NOT IN ('scripted-success-v1','scripted-empty-v1','scripted-blank-v1',
      'scripted-malformed-v1','scripted-crash-v1','scripted-hang-v1','scripted-ignore-term-v1',
      'scripted-flood-v1','scripted-memory-v1','scripted-cpu-v1') OR
    jsonb_typeof(NEW.runtime_profile->'configuration') IS DISTINCT FROM 'object' OR
    (NEW.runtime_profile->'configuration')-ARRAY['beam_size','temperature','language_hint','vad_filter','compute_type']<>'{}'::jsonb OR
    jsonb_typeof(NEW.runtime_profile->'limits') IS DISTINCT FROM 'object' THEN
    RAISE EXCEPTION 'Unsupported fake execution profile' USING ERRCODE='23514';
  END IF;
  FOR v_option IN SELECT jc.key,jc.value FROM jsonb_each(NEW.runtime_profile->'configuration') AS jc LOOP
    IF v_option.key='vad_filter' THEN
      IF jsonb_typeof(v_option.value)<>'boolean' THEN
        RAISE EXCEPTION 'Invalid execution option' USING ERRCODE='23514';
      END IF;
    ELSIF v_option.key IN ('beam_size','temperature') THEN
      IF jsonb_typeof(v_option.value)<>'number' THEN
        RAISE EXCEPTION 'Invalid execution option' USING ERRCODE='23514';
      END IF;
      IF (v_option.key='beam_size' AND (v_option.value::text !~ '^[0-9]+$' OR
          v_option.value::text::numeric NOT BETWEEN 1 AND 100)) OR
        (v_option.key='temperature' AND v_option.value::text::numeric NOT BETWEEN 0 AND 1) THEN
        RAISE EXCEPTION 'Invalid execution option' USING ERRCODE='23514';
      END IF;
    ELSIF v_option.value<>'null'::jsonb AND (jsonb_typeof(v_option.value)<>'string' OR
      (v_option.value #>> '{}') !~ '^[A-Za-z0-9_.:-]{1,128}$') THEN
      RAISE EXCEPTION 'Invalid execution option' USING ERRCODE='23514';
    END IF;
  END LOOP;
  IF NOT (NEW.runtime_profile->'limits' ?& ARRAY['max_segments','max_text_chars','max_language_bytes',
    'max_frame_bytes','max_result_bytes','max_canonical_bytes','cpu_seconds','address_space_bytes','max_fds']) THEN
    RAISE EXCEPTION 'Missing execution limits' USING ERRCODE='23514';
  END IF;
  FOR v_limit IN SELECT jl.key,jl.value FROM jsonb_each(NEW.runtime_profile->'limits') AS jl LOOP
    IF jsonb_typeof(v_limit.value)<>'number' OR v_limit.value::text !~ '^[0-9]+$' OR
      v_limit.value::text::numeric < (CASE v_limit.key WHEN 'max_fds' THEN 16 WHEN 'address_space_bytes' THEN 33554432
        WHEN 'max_frame_bytes' THEN 1024 ELSE 1 END) OR
      v_limit.value::text::numeric > (CASE v_limit.key WHEN 'max_segments' THEN 20000 WHEN 'max_text_chars' THEN 10000
        WHEN 'max_language_bytes' THEN 128 WHEN 'max_frame_bytes' THEN 65536 WHEN 'max_result_bytes' THEN 4194304
        WHEN 'max_canonical_bytes' THEN 2097152 WHEN 'cpu_seconds' THEN 10 WHEN 'address_space_bytes' THEN 134217728
        WHEN 'max_fds' THEN 64 ELSE 0 END) THEN
      RAISE EXCEPTION 'Invalid execution limit' USING ERRCODE='23514';
    END IF;
  END LOOP;
  RETURN NEW;
END $$"""


def _execute(identifier,statement):
    mark_statement(identifier)
    op.execute(statement)
    # Keep the marker only on failure. Later Alembic bookkeeping errors must
    # not be incorrectly attributed to a successfully executed statement.
    mark_statement(None)


def rebind(version):
    suffix='_v5' if version==5 else ''
    for table,trigger,function in (
        ('processing_runs','processing_run_guard','acs_processing_run_guard'),
        ('processing_attempts','processing_attempt_guard','acs_processing_attempt_guard')):
        name='run_guard' if table=='processing_runs' else 'attempt_guard'
        _execute(f'b5.rebind.{name}.drop' if version==5 else None,f'DROP TRIGGER {trigger} ON public.{table}')
        _execute(f'b5.rebind.{name}.create' if version==5 else None,f'CREATE TRIGGER {trigger} BEFORE INSERT OR UPDATE ON public.{table} FOR EACH ROW EXECUTE FUNCTION public.{function}{suffix}()')
    for table in ('processing_runs','processing_attempts'):
        name='run_consistent' if table=='processing_runs' else 'attempt_consistent'
        _execute(f'b5.rebind.{name}.drop' if version==5 else None,f'DROP TRIGGER processing_consistent ON public.{table}')
        _execute(f'b5.rebind.{name}.create' if version==5 else None,f'CREATE CONSTRAINT TRIGGER processing_consistent AFTER INSERT OR UPDATE ON public.{table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.acs_processing_consistent{suffix}()')


def upgrade():
    _execute('b5.lock','LOCK TABLE public.processing_runs, public.processing_attempts IN ACCESS EXCLUSIVE MODE')
    identifiers=('b5.table.create','b5.index.attempt_scope','b5.index.source_scope',
        'b5.check.state.drop','b5.check.state.add','b5.check.phase.drop','b5.check.phase.add',
        'b5.function.run_guard','b5.function.attempt_guard','b5.function.consistent','b5.function.execution_guard')
    for identifier,statement in zip(identifiers,DDL+VERSIONED_FUNCTIONS+(EXECUTION_FUNCTION,),strict=True):
        _execute(identifier,statement)
    rebind(5)
    _execute('b5.trigger.execution_guard','CREATE TRIGGER execution_guard BEFORE INSERT OR UPDATE ON public.processing_attempt_executions FOR EACH ROW EXECUTE FUNCTION public.acs_execution_guard_v5()')
    _execute('b5.trigger.execution_consistent','CREATE CONSTRAINT TRIGGER processing_consistent AFTER INSERT OR UPDATE ON public.processing_attempt_executions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.acs_processing_consistent_v5()')
    _execute('b5.trigger.execution_delete','CREATE TRIGGER execution_delete BEFORE DELETE ON public.processing_attempt_executions FOR EACH ROW EXECUTE FUNCTION public.acs_shared_immutable()')
    _execute('b5.trigger.execution_truncate','CREATE TRIGGER execution_truncate BEFORE TRUNCATE ON public.processing_attempt_executions FOR EACH STATEMENT EXECUTE FUNCTION public.acs_shared_immutable()')


def downgrade():
    if context.is_offline_mode(): raise RuntimeError('Execution downgrade requires online empty-storage verification.')
    bind=op.get_bind()
    bind.execute(sa.text('LOCK TABLE public.processing_attempt_executions, public.processing_runs, public.processing_attempts IN ACCESS EXCLUSIVE MODE'))
    if bind.scalar(sa.text("""SELECT EXISTS(SELECT 1 FROM public.processing_attempt_executions)
      OR EXISTS(SELECT 1 FROM public.processing_runs WHERE phase IN ('executing','result_recorded') OR terminal_code IN
        ('PROVIDER_FAILED','PROVIDER_OUTPUT_INVALID','EXECUTION_RUNTIME_MISMATCH','EXECUTION_OUTCOME_UNKNOWN','CANDIDATE_DISCARDED'))""")):
        raise PopulatedExecutionDowngrade('Populated execution downgrade refused.')
    rebind(4)
    op.drop_table('processing_attempt_executions',schema='public')
    for name,sql in RESTORE_CHECKS.items():
        op.execute(f'ALTER TABLE public.processing_runs DROP CONSTRAINT {name}')
        op.execute(f'ALTER TABLE public.processing_runs ADD CONSTRAINT {name} CHECK ({sql})')
    for function in ('acs_execution_guard_v5','acs_processing_consistent_v5','acs_processing_attempt_guard_v5','acs_processing_run_guard_v5'):
        op.execute(f'DROP FUNCTION public.{function}()')

DDL = (
    """CREATE TABLE public.processing_attempt_executions (
	id UUID NOT NULL,
	attempt_id UUID NOT NULL,
	run_id UUID NOT NULL,
	consultation_id UUID NOT NULL,
	source_id UUID NOT NULL,
	input_hash VARCHAR(64) NOT NULL,
	execution_policy_hash VARCHAR(64) NOT NULL,
	runtime_profile JSONB NOT NULL,
	started_at TIMESTAMP WITH TIME ZONE NOT NULL,
	supervisor_instance_id UUID NOT NULL,
	host_boot_id UUID NOT NULL,
	worker_session_id UUID NOT NULL,
	admission_id UUID NOT NULL,
	result_recorded_at TIMESTAMP WITH TIME ZONE,
	candidate_content_hash VARCHAR(64),
	candidate_binding_hash VARCHAR(64),
	PRIMARY KEY (id),
	CONSTRAINT fk_execution_attempt FOREIGN KEY(attempt_id, run_id, consultation_id) REFERENCES public.processing_attempts (id, run_id, consultation_id) ON DELETE RESTRICT,
	CONSTRAINT fk_execution_source FOREIGN KEY(source_id, consultation_id) REFERENCES public.transcription_sources (id, consultation_id) ON DELETE RESTRICT,
	CONSTRAINT uq_execution_attempt UNIQUE (attempt_id),
	CONSTRAINT ck_execution_hashes CHECK (input_hash ~ '^[0-9a-f]{64}$' AND execution_policy_hash ~ '^[0-9a-f]{64}$'),
	CONSTRAINT ck_execution_runtime CHECK (jsonb_typeof(runtime_profile)='object' AND octet_length(runtime_profile::text)<=8192),
	CONSTRAINT ck_execution_result CHECK ((result_recorded_at IS NULL AND candidate_content_hash IS NULL AND candidate_binding_hash IS NULL) OR (result_recorded_at IS NOT NULL AND result_recorded_at>=started_at AND candidate_content_hash IS NOT NULL AND candidate_binding_hash IS NOT NULL AND candidate_content_hash ~ '^[0-9a-f]{64}$' AND candidate_binding_hash ~ '^[0-9a-f]{64}$'))
)""",
    """CREATE INDEX ix_execution_attempt_scope ON public.processing_attempt_executions (attempt_id, run_id, consultation_id)""",
    """CREATE INDEX ix_execution_source_scope ON public.processing_attempt_executions (source_id, consultation_id)""",
    """ALTER TABLE public.processing_runs DROP CONSTRAINT ck_run_state""",
    """ALTER TABLE public.processing_runs ADD CONSTRAINT ck_run_state CHECK ((status='running' AND phase IN ('claimable','input_verification','input_verified','executing','result_recorded','retry_wait','cancelling') AND finished_at IS NULL AND terminal_code IS NULL AND terminal_receipt_id IS NULL AND terminal_audit_id IS NULL AND terminal_consultation_version IS NULL) OR (status IN ('failed','cancelled','superseded') AND phase='terminal' AND finished_at IS NOT NULL AND terminal_code IS NOT NULL AND terminal_receipt_id IS NOT NULL AND terminal_audit_id IS NOT NULL AND terminal_consultation_version IS NOT NULL AND terminal_consultation_version>=1 AND active_attempt_id IS NULL AND retry_not_before IS NULL))""",
    """ALTER TABLE public.processing_runs DROP CONSTRAINT ck_run_phase""",
    """ALTER TABLE public.processing_runs ADD CONSTRAINT ck_run_phase CHECK ((active_attempt_id IS NOT NULL)=(phase IN ('input_verification','input_verified','executing','result_recorded','cancelling')) AND (retry_not_before IS NOT NULL)=(phase='retry_wait') AND (phase<>'cancelling' OR cancel_requested_at IS NOT NULL))""",
)

VERSIONED_FUNCTIONS = (
    """CREATE FUNCTION public.acs_processing_run_guard_v5() RETURNS trigger LANGUAGE plpgsql AS $$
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
          (OLD.phase='input_verified' AND NEW.phase IN ('executing','retry_wait','cancelling','terminal')) OR
          (OLD.phase='executing' AND NEW.phase IN ('result_recorded','cancelling','terminal')) OR
          (OLD.phase='result_recorded' AND NEW.phase IN ('cancelling','terminal')) OR
          (OLD.phase='cancelling' AND NEW.phase='terminal')) THEN
          RAISE EXCEPTION 'Illegal intent phase' USING ERRCODE='23514';
        END IF;
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_processing_attempt_guard_v5() RETURNS trigger LANGUAGE plpgsql AS $$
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
      IF EXISTS (SELECT 1 FROM public.processing_attempt_executions AS pe WHERE pe.run_id=NEW.run_id)
        AND (TG_OP='INSERT' OR NEW.state='released_retry' OR NEW.error_code='WORKER_LOST') THEN
        RAISE EXCEPTION 'Executed intent cannot use pre-execution retry or loss' USING ERRCODE='23514';
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_processing_consistent_v5() RETURNS trigger LANGUAGE plpgsql AS $$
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
          (r.phase IN ('input_verified','executing','result_recorded') AND v_attempt.input_verified_at IS NULL) OR
          (r.phase='input_verification' AND v_attempt.input_verified_at IS NOT NULL) THEN
          RAISE EXCEPTION 'Invalid active processing attempt' USING ERRCODE='23514';
        END IF;
      END IF;
      IF r.phase IN ('executing','result_recorded') AND NOT EXISTS (
        SELECT 1 FROM public.processing_attempt_executions AS pe WHERE pe.attempt_id=r.active_attempt_id
          AND pe.run_id=r.id AND pe.consultation_id=r.consultation_id AND pe.source_id=r.source_id
          AND pe.input_hash=r.input_hash AND ((r.phase='executing' AND pe.result_recorded_at IS NULL)
            OR (r.phase='result_recorded' AND pe.result_recorded_at IS NOT NULL))) THEN
        RAISE EXCEPTION 'Incomplete execution lifecycle' USING ERRCODE='23514';
      END IF;
      IF r.phase IN ('claimable','retry_wait','input_verification','input_verified') AND EXISTS (
        SELECT 1 FROM public.processing_attempt_executions AS pe WHERE pe.run_id=r.id) THEN
        RAISE EXCEPTION 'Executed intent cannot return to pre-execution' USING ERRCODE='23514';
      END IF;
      IF EXISTS (SELECT 1 FROM public.processing_attempt_executions AS pe
          JOIN public.processing_attempts AS pa ON pa.id=pe.attempt_id
          WHERE pe.run_id=r.id AND (pe.source_id<>r.source_id OR pe.input_hash<>r.input_hash
            OR pa.input_verified_at IS NULL OR pa.verified_input_hash<>r.input_hash
            OR pa.state='released_retry' OR pa.error_code='WORKER_LOST')) THEN
        RAISE EXCEPTION 'Invalid executed attempt history' USING ERRCODE='23514';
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
          WHEN 'AUTHORITY_REVOKED' THEN 403 WHEN 'PROVIDER_FAILED' THEN 503
          WHEN 'PROVIDER_OUTPUT_INVALID' THEN 502 WHEN 'EXECUTION_RUNTIME_MISMATCH' THEN 503
          WHEN 'EXECUTION_OUTCOME_UNKNOWN' THEN 503 WHEN 'CANDIDATE_DISCARDED' THEN 409 ELSE NULL END;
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
)

RESTORE_CHECKS = {'ck_run_state': "(status='running' AND phase IN ('claimable','input_verification','input_verified','retry_wait','cancelling') AND finished_at IS NULL AND terminal_code IS NULL AND terminal_receipt_id IS NULL AND terminal_audit_id IS NULL AND terminal_consultation_version IS NULL) OR (status IN ('failed','cancelled','superseded') AND phase='terminal' AND finished_at IS NOT NULL AND terminal_code IS NOT NULL AND terminal_receipt_id IS NOT NULL AND terminal_audit_id IS NOT NULL AND terminal_consultation_version IS NOT NULL AND terminal_consultation_version>=1 AND active_attempt_id IS NULL AND retry_not_before IS NULL)", 'ck_run_phase': "(active_attempt_id IS NOT NULL)=(phase IN ('input_verification','input_verified','cancelling')) AND (retry_not_before IS NOT NULL)=(phase='retry_wait') AND (phase<>'cancelling' OR cancel_requested_at IS NOT NULL)"}
