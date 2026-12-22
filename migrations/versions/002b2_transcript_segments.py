"""Frozen additive machine transcript storage; no live ORM imports."""
from alembic import context, op
import sqlalchemy as sa

revision = "002b2_transcript_segments"
down_revision = "002b1_shared_foundation"
branch_labels = None
depends_on = None

DDL = (
    """CREATE TABLE public.transcript_segments (
	id UUID NOT NULL,
	revision_id UUID NOT NULL,
	consultation_id UUID NOT NULL,
	revision_kind VARCHAR(16) DEFAULT 'transcript' NOT NULL,
	ordinal BIGINT NOT NULL,
	source_index BIGINT NOT NULL,
	start_ms BIGINT NOT NULL,
	end_ms BIGINT NOT NULL,
	text TEXT NOT NULL,
	timing_origin VARCHAR(16) DEFAULT 'asr' NOT NULL,
	overlap BOOLEAN DEFAULT false NOT NULL,
	flags JSONB DEFAULT '[]'::jsonb NOT NULL,
	quality JSONB DEFAULT '{}'::jsonb NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT fk_segment_revision FOREIGN KEY(revision_id, consultation_id, revision_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT,
	CONSTRAINT uq_segment_ordinal UNIQUE (revision_id, ordinal),
	CONSTRAINT uq_segment_source_index UNIQUE (revision_id, source_index),
	CONSTRAINT uq_segment_identity UNIQUE (id, revision_id),
	CONSTRAINT ck_segment_kind CHECK (revision_kind = 'transcript'),
	CONSTRAINT ck_segment_indices CHECK (ordinal >= 0 AND source_index >= 0),
	CONSTRAINT ck_segment_interval CHECK (start_ms >= 0 AND end_ms > start_ms),
	CONSTRAINT ck_segment_text CHECK (char_length(text) <= 10000),
	CONSTRAINT ck_segment_machine_profile CHECK (timing_origin = 'asr' AND NOT overlap AND flags = '[]'::jsonb AND quality = '{}'::jsonb)
)""",
    """CREATE INDEX ix_segment_revision_scope ON public.transcript_segments (revision_id, consultation_id, revision_kind)""",
)

# This namespace is reserved only from this revision onward; never reinterpret
# an existing immutable envelope whose hash did not cover these children.
PREFLIGHT = """DO $$ BEGIN
  LOCK TABLE public.artifact_revisions IN ACCESS EXCLUSIVE MODE;
  IF EXISTS (SELECT 1 FROM public.artifact_revisions WHERE payload ? 'transcript_storage') THEN
    RAISE EXCEPTION 'Reserved transcript profile already exists' USING ERRCODE = '23514';
  END IF;
END $$"""

FUNCTIONS = (
    """CREATE FUNCTION public.acs_transcript_profile() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE p jsonb := NEW.payload; binding jsonb := NEW.provenance->'audio_identity'; n numeric; d numeric;
      warning_item jsonb; ordinal_value jsonb;
    BEGIN
      IF NOT (p ? 'transcript_storage') THEN RETURN NEW; END IF;
      IF NEW.kind <> 'transcript' OR NEW.origin <> 'ai' OR NEW.creator_kind <> 'service'
         OR p->>'transcript_storage' IS DISTINCT FROM 'segments-v1'
         OR jsonb_typeof(p->'transcript_storage') IS DISTINCT FROM 'string'
         OR NOT (p ?& ARRAY['transcript_storage','segment_count','language','audio_duration_ms','timing_status','warnings'])
         OR p - ARRAY['transcript_storage','segment_count','language','audio_duration_ms','timing_status','warnings'] <> '{}'::jsonb
         OR jsonb_typeof(p->'language') IS DISTINCT FROM 'string'
         OR length(btrim(p->>'language', U&'\\0009\\000A\\000B\\000C\\000D\\001C\\001D\\001E\\001F\\0020\\0085\\00A0\\1680\\2000\\2001\\2002\\2003\\2004\\2005\\2006\\2007\\2008\\2009\\200A\\2028\\2029\\202F\\205F\\3000')) = 0
         OR p->>'timing_status' IS DISTINCT FROM 'estimated'
         OR jsonb_typeof(p->'timing_status') IS DISTINCT FROM 'string'
         OR jsonb_typeof(p->'segment_count') IS DISTINCT FROM 'number'
         OR jsonb_typeof(p->'audio_duration_ms') IS DISTINCT FROM 'number'
         OR coalesce(p->>'segment_count','') !~ '^[0-9]+$'
         OR coalesce(p->>'audio_duration_ms','') !~ '^[0-9]+$'
         OR jsonb_typeof(p->'warnings') IS DISTINCT FROM 'array'
         OR jsonb_typeof(binding) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Invalid transcript profile' USING ERRCODE = '23514';
      END IF;
      n := (p->>'segment_count')::numeric; d := (p->>'audio_duration_ms')::numeric;
      IF n > 20000 OR d < 1 OR d > 9223372036854775807 THEN
        RAISE EXCEPTION 'Invalid transcript bounds' USING ERRCODE = '23514';
      END IF;
      IF jsonb_array_length(p->'warnings') NOT BETWEEN 1 AND 3 THEN
        RAISE EXCEPTION 'Invalid transcript warnings' USING ERRCODE = '23514';
      END IF;
      FOR warning_item IN SELECT value FROM jsonb_array_elements(p->'warnings') LOOP
        IF jsonb_typeof(warning_item) IS DISTINCT FROM 'object'
           OR jsonb_typeof(warning_item->'code') IS DISTINCT FROM 'string'
           OR jsonb_typeof(warning_item->'ordinals') IS DISTINCT FROM 'array' THEN
          RAISE EXCEPTION 'Invalid transcript warnings' USING ERRCODE = '23514';
        END IF;
        IF jsonb_array_length(warning_item->'ordinals') > n THEN
          RAISE EXCEPTION 'Invalid transcript warning ordinals' USING ERRCODE = '23514';
        END IF;
        FOR ordinal_value IN SELECT value FROM jsonb_array_elements(warning_item->'ordinals') LOOP
          IF jsonb_typeof(ordinal_value) IS DISTINCT FROM 'number'
             OR ordinal_value::text !~ '^[0-9]+$' THEN
            RAISE EXCEPTION 'Invalid transcript warning ordinals' USING ERRCODE = '23514';
          END IF;
          IF ordinal_value::text::numeric >= n THEN
            RAISE EXCEPTION 'Invalid transcript warning ordinals' USING ERRCODE = '23514';
          END IF;
        END LOOP;
      END LOOP;
      -- The unchanged revision_insert trigger verifies the complete binding,
      -- actual author/consultation, pinned identity and contiguous sequence.
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_transcript_child() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE parent public.artifact_revisions%ROWTYPE;
    BEGIN
      SELECT * INTO parent FROM public.artifact_revisions WHERE id=NEW.revision_id FOR UPDATE;
      IF NOT FOUND THEN RAISE EXCEPTION 'Unknown transcript parent' USING ERRCODE = '23503'; END IF;
      IF parent.kind <> 'transcript' OR parent.consultation_id <> NEW.consultation_id
         OR parent.payload->>'transcript_storage' IS DISTINCT FROM 'segments-v1' THEN
        RAISE EXCEPTION 'Invalid transcript parent' USING ERRCODE = '23514';
      END IF;
      IF NEW.ordinal >= (parent.payload->>'segment_count')::bigint
         OR NEW.source_index >= (parent.payload->>'segment_count')::bigint
         OR NEW.end_ms > (parent.payload->>'audio_duration_ms')::bigint THEN
        RAISE EXCEPTION 'Invalid transcript child bounds' USING ERRCODE = '23514';
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_transcript_complete() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE n bigint := (NEW.payload->>'segment_count')::bigint;
      actual bigint; expected jsonb := '[{"code":"DIARIZATION_NOT_RUN","ordinals":[]}]'::jsonb; blank jsonb;
    BEGIN
      SELECT count(*) INTO actual FROM public.transcript_segments WHERE revision_id=NEW.id;
      -- Unique, nonnegative ordinals/source indices below N imply dense 0..N-1.
      IF actual <> n THEN
        RAISE EXCEPTION 'Incomplete transcript children' USING ERRCODE = '23514';
      END IF;
      IF EXISTS (
        SELECT 1 FROM (
          SELECT start_ms, source_index,
            lag(start_ms) OVER (ORDER BY ordinal) AS previous_start,
            lag(source_index) OVER (ORDER BY ordinal) AS previous_source
          FROM public.transcript_segments WHERE revision_id=NEW.id
        ) s WHERE start_ms < previous_start OR (start_ms = previous_start AND source_index < previous_source)
      ) THEN RAISE EXCEPTION 'Invalid transcript order' USING ERRCODE = '23514'; END IF;
      IF n = 0 THEN expected := expected || '[{"code":"EMPTY_TRANSCRIPT","ordinals":[]}]'::jsonb; END IF;
      -- Explicit Unicode whitespace matches Python str.strip, independently of locale.
      SELECT jsonb_agg(ordinal ORDER BY ordinal) INTO blank FROM public.transcript_segments
        WHERE revision_id=NEW.id AND btrim(text, U&'\\0009\\000A\\000B\\000C\\000D\\001C\\001D\\001E\\001F\\0020\\0085\\00A0\\1680\\2000\\2001\\2002\\2003\\2004\\2005\\2006\\2007\\2008\\2009\\200A\\2028\\2029\\202F\\205F\\3000') = '';
      IF blank IS NOT NULL THEN
        expected := expected || jsonb_build_array(jsonb_build_object('code','EMPTY_SEGMENT_TEXT','ordinals',blank));
      END IF;
      IF NEW.payload->'warnings' IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'Invalid transcript warnings' USING ERRCODE = '23514';
      END IF;
      RETURN NEW;
    END $$""",
)

TRIGGERS = (
    "CREATE TRIGGER transcript_profile BEFORE INSERT ON public.artifact_revisions FOR EACH ROW EXECUTE FUNCTION public.acs_transcript_profile()",
    "CREATE TRIGGER transcript_child BEFORE INSERT ON public.transcript_segments FOR EACH ROW EXECUTE FUNCTION public.acs_transcript_child()",
    "CREATE CONSTRAINT TRIGGER transcript_complete AFTER INSERT ON public.artifact_revisions DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.payload ? 'transcript_storage') EXECUTE FUNCTION public.acs_transcript_complete()",
    "CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON public.transcript_segments FOR EACH ROW EXECUTE FUNCTION public.acs_shared_immutable()",
    "CREATE TRIGGER immutable_history_truncate BEFORE TRUNCATE ON public.transcript_segments FOR EACH STATEMENT EXECUTE FUNCTION public.acs_shared_immutable()",
)


def upgrade():
    op.execute(PREFLIGHT)
    for statement in DDL + FUNCTIONS + TRIGGERS:
        op.execute(statement)


def downgrade():
    if context.is_offline_mode():
        raise RuntimeError("Transcript downgrade requires online empty-storage verification.")
    bind = op.get_bind()
    bind.execute(sa.text("LOCK TABLE public.artifact_revisions, public.transcript_segments IN ACCESS EXCLUSIVE MODE"))
    if bind.scalar(sa.text("""SELECT EXISTS (SELECT 1 FROM public.transcript_segments)
      OR EXISTS (SELECT 1 FROM public.artifact_revisions WHERE payload ? 'transcript_storage')""")):
        raise RuntimeError("Populated transcript downgrade refused.")
    op.execute("DROP TRIGGER transcript_complete ON public.artifact_revisions")
    op.execute("DROP TRIGGER transcript_profile ON public.artifact_revisions")
    op.drop_table("transcript_segments", schema="public")
    for function in ("acs_transcript_complete", "acs_transcript_child", "acs_transcript_profile"):
        op.execute(f"DROP FUNCTION public.{function}()")
