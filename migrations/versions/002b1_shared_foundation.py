"""Shared consultation/revision foundation; frozen additive PostgreSQL DDL.

No imports of live ORM definitions, no legacy backfill and no new enum types.
"""
from alembic import context, op
import sqlalchemy as sa

revision = "002b1_shared_foundation"
down_revision = "002b0_v1_baseline"
branch_labels = None
depends_on = None

TABLES = ('review_principals', 'audio_access_grants', 'consultations', 'consultation_grants', 'artifact_revisions', 'audit_events', 'mutation_receipts')

DDL = (
    """CREATE TABLE public.review_principals (
	id UUID NOT NULL,
	issuer TEXT NOT NULL,
	subject TEXT NOT NULL,
	display_name TEXT NOT NULL,
	kind VARCHAR(16) NOT NULL,
	active BOOLEAN DEFAULT true NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_principal_identity UNIQUE (issuer, subject),
	CONSTRAINT uq_principal_kind UNIQUE (id, kind),
	CONSTRAINT ck_principal_kind CHECK (kind IN ('human','service','demo')),
	CONSTRAINT ck_principal_identity CHECK (length(btrim(issuer)) > 0 AND length(btrim(subject)) > 0)
)""",
    """CREATE TABLE public.audio_access_grants (
	id UUID NOT NULL,
	audio_id UUID NOT NULL,
	principal_id UUID NOT NULL,
	permission VARCHAR(16) NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_audio_grant UNIQUE (audio_id, principal_id, permission),
	CONSTRAINT ck_audio_permission CHECK (permission IN ('read','attach')),
	FOREIGN KEY(audio_id) REFERENCES public.audio_files (id) ON DELETE RESTRICT,
	FOREIGN KEY(principal_id) REFERENCES public.review_principals (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE public.consultations (
	id UUID NOT NULL,
	audio_id UUID NOT NULL,
	created_by UUID NOT NULL,
	mode VARCHAR(16) NOT NULL,
	version BIGINT DEFAULT '1' NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	transcript_head_id UUID,
	transcript_head_kind VARCHAR(16) DEFAULT 'transcript' NOT NULL,
	soap_head_id UUID,
	soap_head_kind VARCHAR(16) DEFAULT 'soap' NOT NULL,
	icd_head_id UUID,
	icd_head_kind VARCHAR(16) DEFAULT 'icd' NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_head_transcript CHECK (transcript_head_kind = 'transcript'),
	CONSTRAINT ck_head_soap CHECK (soap_head_kind = 'soap'),
	CONSTRAINT ck_head_icd CHECK (icd_head_kind = 'icd'),
	CONSTRAINT uq_consultation_audio UNIQUE (audio_id),
	CONSTRAINT ck_consultation_mode CHECK (mode IN ('clinical','demo')),
	CONSTRAINT ck_consultation_version CHECK (version >= 1),
	FOREIGN KEY(audio_id) REFERENCES public.audio_files (id) ON DELETE RESTRICT,
	FOREIGN KEY(created_by) REFERENCES public.review_principals (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE public.consultation_grants (
	id UUID NOT NULL,
	consultation_id UUID NOT NULL,
	principal_id UUID NOT NULL,
	permission VARCHAR(16) NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_consultation_grant UNIQUE (consultation_id, principal_id, permission),
	CONSTRAINT ck_consultation_permission CHECK (permission IN ('read','edit','review','approve')),
	FOREIGN KEY(consultation_id) REFERENCES public.consultations (id) ON DELETE RESTRICT,
	FOREIGN KEY(principal_id) REFERENCES public.review_principals (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE public.artifact_revisions (
	id UUID NOT NULL,
	consultation_id UUID NOT NULL,
	kind VARCHAR(16) NOT NULL,
	sequence BIGINT NOT NULL,
	parent_revision_id UUID,
	source_transcript_id UUID,
	source_soap_id UUID,
	transcript_kind VARCHAR(16) DEFAULT 'transcript' NOT NULL,
	soap_kind VARCHAR(16) DEFAULT 'soap' NOT NULL,
	origin VARCHAR(16) NOT NULL,
	created_by UUID NOT NULL,
	creator_kind VARCHAR(16) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	content_hash VARCHAR(64) NOT NULL,
	hash_version VARCHAR(32) DEFAULT 'acs-content-v1' NOT NULL,
	payload JSONB NOT NULL,
	provenance JSONB NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_revision_sequence UNIQUE (consultation_id, kind, sequence),
	CONSTRAINT uq_revision_typed UNIQUE (id, consultation_id, kind),
	CONSTRAINT uq_revision_source UNIQUE (id, consultation_id, source_transcript_id),
	CONSTRAINT fk_revision_author FOREIGN KEY(created_by, creator_kind) REFERENCES public.review_principals (id, kind) ON DELETE RESTRICT,
	CONSTRAINT fk_revision_parent FOREIGN KEY(parent_revision_id, consultation_id, kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT,
	CONSTRAINT fk_revision_transcript FOREIGN KEY(source_transcript_id, consultation_id, transcript_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT,
	CONSTRAINT fk_revision_soap FOREIGN KEY(source_soap_id, consultation_id, soap_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT,
	CONSTRAINT fk_revision_soap_lineage FOREIGN KEY(source_soap_id, consultation_id, source_transcript_id) REFERENCES public.artifact_revisions (id, consultation_id, source_transcript_id) ON DELETE RESTRICT,
	CONSTRAINT ck_revision_kind_sequence CHECK (kind IN ('transcript','soap','icd') AND sequence > 0),
	CONSTRAINT ck_revision_source_kinds CHECK (transcript_kind = 'transcript' AND soap_kind = 'soap'),
	CONSTRAINT ck_revision_sources CHECK ((kind='transcript' AND source_transcript_id IS NULL AND source_soap_id IS NULL) OR (kind='soap' AND source_transcript_id IS NOT NULL AND source_soap_id IS NULL) OR (kind='icd' AND source_transcript_id IS NOT NULL AND source_soap_id IS NOT NULL)),
	CONSTRAINT ck_revision_authorship CHECK ((origin='ai' AND creator_kind='service') OR (origin='human' AND creator_kind IN ('human','demo')) OR (origin='legacy_import' AND creator_kind IN ('human','service','demo'))),
	CONSTRAINT ck_revision_human_parent CHECK (origin <> 'human' OR sequence = 1 OR parent_revision_id IS NOT NULL),
	CONSTRAINT ck_revision_hash CHECK (content_hash ~ '^[0-9a-f]{64}$'),
	CONSTRAINT ck_revision_hash_version CHECK (hash_version = 'acs-content-v1'),
	CONSTRAINT ck_revision_envelope CHECK (jsonb_typeof(payload)='object' AND jsonb_typeof(provenance)='object' AND NOT (payload ?| ARRAY['segments','speakers','items'])),
	FOREIGN KEY(consultation_id) REFERENCES public.consultations (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE public.audit_events (
	id UUID NOT NULL,
	consultation_id UUID NOT NULL,
	actor_id UUID NOT NULL,
	action TEXT NOT NULL,
	target_type TEXT NOT NULL,
	target_id UUID NOT NULL,
	request_id UUID NOT NULL,
	consultation_version BIGINT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	safe_metadata JSONB NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_audit_metadata CHECK (consultation_version >= 1 AND jsonb_typeof(safe_metadata)='object'),
	FOREIGN KEY(consultation_id) REFERENCES public.consultations (id) ON DELETE RESTRICT,
	FOREIGN KEY(actor_id) REFERENCES public.review_principals (id) ON DELETE RESTRICT
)""",
    """CREATE TABLE public.mutation_receipts (
	id UUID NOT NULL,
	consultation_id UUID,
	scope_key UUID NOT NULL,
	principal_id UUID NOT NULL,
	route_scope TEXT NOT NULL,
	idempotency_key VARCHAR(128) NOT NULL,
	request_hash VARCHAR(64) NOT NULL,
	result_ids JSONB NOT NULL,
	resulting_version BIGINT NOT NULL,
	status_code INTEGER NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_receipt_intent UNIQUE (scope_key, principal_id, route_scope, idempotency_key),
	CONSTRAINT ck_receipt_values CHECK (request_hash ~ '^[0-9a-f]{64}$' AND resulting_version >= 1 AND status_code BETWEEN 200 AND 599 AND length(route_scope)>0 AND idempotency_key ~ '^[ -~]{1,128}$' AND length(btrim(idempotency_key)) > 0 AND jsonb_typeof(result_ids)='object'),
	FOREIGN KEY(consultation_id) REFERENCES public.consultations (id) ON DELETE RESTRICT,
	FOREIGN KEY(principal_id) REFERENCES public.review_principals (id) ON DELETE RESTRICT
)""",
    """CREATE INDEX ix_public_audio_access_grants_audio_id ON public.audio_access_grants (audio_id)""",
    """CREATE INDEX ix_public_audio_access_grants_principal_id ON public.audio_access_grants (principal_id)""",
    """CREATE INDEX ix_consultation_created ON public.consultations (created_at, id)""",
    """CREATE INDEX ix_public_consultations_audio_id ON public.consultations (audio_id)""",
    """CREATE INDEX ix_public_consultations_created_by ON public.consultations (created_by)""",
    """CREATE INDEX ix_public_consultations_icd_head_id ON public.consultations (icd_head_id)""",
    """CREATE INDEX ix_public_consultations_soap_head_id ON public.consultations (soap_head_id)""",
    """CREATE INDEX ix_public_consultations_transcript_head_id ON public.consultations (transcript_head_id)""",
    """CREATE INDEX ix_public_consultation_grants_consultation_id ON public.consultation_grants (consultation_id)""",
    """CREATE INDEX ix_public_consultation_grants_principal_id ON public.consultation_grants (principal_id)""",
    """CREATE INDEX ix_public_artifact_revisions_consultation_id ON public.artifact_revisions (consultation_id)""",
    """CREATE INDEX ix_public_artifact_revisions_created_by ON public.artifact_revisions (created_by)""",
    """CREATE INDEX ix_public_artifact_revisions_parent_revision_id ON public.artifact_revisions (parent_revision_id)""",
    """CREATE INDEX ix_public_artifact_revisions_source_soap_id ON public.artifact_revisions (source_soap_id)""",
    """CREATE INDEX ix_public_artifact_revisions_source_transcript_id ON public.artifact_revisions (source_transcript_id)""",
    """CREATE INDEX ix_audit_order ON public.audit_events (consultation_id, created_at, id)""",
    """CREATE INDEX ix_public_audit_events_actor_id ON public.audit_events (actor_id)""",
    """CREATE INDEX ix_public_audit_events_consultation_id ON public.audit_events (consultation_id)""",
    """CREATE INDEX ix_public_mutation_receipts_consultation_id ON public.mutation_receipts (consultation_id)""",
    """CREATE INDEX ix_public_mutation_receipts_principal_id ON public.mutation_receipts (principal_id)""",
    """ALTER TABLE public.consultations ADD CONSTRAINT fk_head_icd FOREIGN KEY(icd_head_id, id, icd_head_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT""",
    """ALTER TABLE public.consultations ADD CONSTRAINT fk_head_soap FOREIGN KEY(soap_head_id, id, soap_head_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT""",
    """ALTER TABLE public.consultations ADD CONSTRAINT fk_head_transcript FOREIGN KEY(transcript_head_id, id, transcript_head_kind) REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT""",
)

FUNCTIONS = (
    """CREATE FUNCTION public.acs_shared_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION 'Immutable shared history' USING ERRCODE = '23514';
    END $$""",
    """CREATE FUNCTION public.acs_principal_identity() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF (NEW.id, NEW.issuer, NEW.subject, NEW.kind, NEW.created_at) IS DISTINCT FROM
         (OLD.id, OLD.issuer, OLD.subject, OLD.kind, OLD.created_at) THEN
        RAISE EXCEPTION 'Principal identity is immutable' USING ERRCODE = '23514';
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_revision_insert() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE consultation_mode text; consultation_audio uuid; author_kind text; author_active boolean;
      parent_sequence bigint; next_sequence bigint; binding jsonb; pinned jsonb;
    BEGIN
      SELECT mode, audio_id INTO consultation_mode, consultation_audio FROM public.consultations WHERE id=NEW.consultation_id FOR UPDATE;
      IF NOT FOUND THEN RAISE EXCEPTION 'Unknown consultation' USING ERRCODE = '23503'; END IF;
      binding := NEW.provenance->'audio_identity';
      SELECT provenance->'audio_identity' INTO pinned FROM public.artifact_revisions
        WHERE consultation_id=NEW.consultation_id AND jsonb_typeof(provenance->'audio_identity')='object'
        ORDER BY created_at, id LIMIT 1;
      IF binding IS NOT NULL AND binding <> 'null'::jsonb THEN
        IF jsonb_typeof(binding) <> 'object'
           OR jsonb_typeof(binding->'audio_id') IS DISTINCT FROM 'string'
           OR jsonb_typeof(binding->'sha256') IS DISTINCT FROM 'string'
           OR jsonb_typeof(binding->'byte_length') IS DISTINCT FROM 'number'
           OR jsonb_typeof(binding->'binding_origin') IS DISTINCT FROM 'string'
           OR length(btrim(coalesce(binding->>'binding_origin',''))) = 0
           OR (binding->>'audio_id') IS DISTINCT FROM consultation_audio::text
           OR coalesce(binding->>'sha256','') !~ '^[0-9a-f]{64}$'
           OR coalesce(binding->>'byte_length','') !~ '^[0-9]+$' THEN
          RAISE EXCEPTION 'Invalid audio binding' USING ERRCODE = '23514';
        END IF;
      END IF;
      IF pinned IS NOT NULL AND binding IS DISTINCT FROM pinned THEN
        RAISE EXCEPTION 'Audio binding cannot change' USING ERRCODE = '23514';
      END IF;
      SELECT kind, active INTO author_kind, author_active FROM public.review_principals WHERE id=NEW.created_by FOR SHARE;
      IF NOT FOUND OR NOT author_active OR author_kind <> NEW.creator_kind
         OR (author_kind='demo' AND consultation_mode <> 'demo') THEN
        RAISE EXCEPTION 'Invalid revision author' USING ERRCODE = '23514';
      END IF;
      SELECT coalesce(max(sequence),0)+1 INTO next_sequence FROM public.artifact_revisions
        WHERE consultation_id=NEW.consultation_id AND kind=NEW.kind;
      IF NEW.sequence <> next_sequence THEN
        RAISE EXCEPTION 'Invalid revision sequence' USING ERRCODE = '23514';
      END IF;
      IF NEW.parent_revision_id IS NOT NULL THEN
        SELECT sequence INTO parent_sequence FROM public.artifact_revisions
          WHERE id=NEW.parent_revision_id AND consultation_id=NEW.consultation_id AND kind=NEW.kind;
        IF NOT FOUND OR parent_sequence >= NEW.sequence THEN
          RAISE EXCEPTION 'Invalid parent lineage' USING ERRCODE = '23514';
        END IF;
      END IF;
      IF NEW.source_transcript_id IS NOT NULL THEN
        PERFORM 1 FROM public.artifact_revisions WHERE id=NEW.source_transcript_id
          AND consultation_id=NEW.consultation_id AND kind='transcript';
        IF NOT FOUND THEN RAISE EXCEPTION 'Transcript source must already exist' USING ERRCODE = '23503'; END IF;
      END IF;
      IF NEW.source_soap_id IS NOT NULL THEN
        PERFORM 1 FROM public.artifact_revisions WHERE id=NEW.source_soap_id
          AND consultation_id=NEW.consultation_id AND kind='soap';
        IF NOT FOUND THEN RAISE EXCEPTION 'SOAP source must already exist' USING ERRCODE = '23503'; END IF;
      END IF;
      RETURN NEW;
    END $$""",
    """CREATE FUNCTION public.acs_consultation_update() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE head_name text; old_head uuid; new_head uuid; old_sequence bigint; new_sequence bigint;
      creator_kind text; creator_active boolean;
    BEGIN
      IF TG_OP = 'INSERT' THEN
        IF NEW.version <> 1 OR NEW.transcript_head_id IS NOT NULL
           OR NEW.soap_head_id IS NOT NULL OR NEW.icd_head_id IS NOT NULL THEN
          RAISE EXCEPTION 'Consultation must start at version one without heads' USING ERRCODE = '23514';
        END IF;
        SELECT kind, active INTO creator_kind, creator_active FROM public.review_principals
          WHERE id=NEW.created_by FOR SHARE;
        IF NOT FOUND OR NOT creator_active OR (creator_kind='demo' AND NEW.mode <> 'demo') THEN
          RAISE EXCEPTION 'Invalid consultation creator' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
      END IF;
      IF (NEW.id, NEW.audio_id, NEW.mode, NEW.created_by, NEW.created_at) IS DISTINCT FROM
         (OLD.id, OLD.audio_id, OLD.mode, OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION 'Consultation identity is immutable' USING ERRCODE = '23514';
      END IF;
      IF NEW.version < OLD.version OR NEW.version > OLD.version+1 THEN
        RAISE EXCEPTION 'Invalid consultation version' USING ERRCODE = '23514';
      END IF;
      IF (NEW.transcript_head_id, NEW.soap_head_id, NEW.icd_head_id) IS DISTINCT FROM
         (OLD.transcript_head_id, OLD.soap_head_id, OLD.icd_head_id) AND NEW.version <> OLD.version+1 THEN
        RAISE EXCEPTION 'Head change requires version increment' USING ERRCODE = '23514';
      END IF;
      FOREACH head_name IN ARRAY ARRAY['transcript_head_id','soap_head_id','icd_head_id'] LOOP
        old_head := (to_jsonb(OLD)->>head_name)::uuid;
        new_head := (to_jsonb(NEW)->>head_name)::uuid;
        IF old_head IS NOT NULL AND new_head IS DISTINCT FROM old_head THEN
          SELECT sequence INTO old_sequence FROM public.artifact_revisions WHERE id=old_head;
          SELECT sequence INTO new_sequence FROM public.artifact_revisions WHERE id=new_head;
          IF new_head IS NULL OR new_sequence IS NULL OR new_sequence <= old_sequence THEN
            RAISE EXCEPTION 'Head cannot rewind history' USING ERRCODE = '23514';
          END IF;
        END IF;
      END LOOP;
      RETURN NEW;
    END $$""",
)


def upgrade():
    for statement in DDL + FUNCTIONS:
        op.execute(statement)
    for table in ("artifact_revisions", "audit_events", "mutation_receipts"):
        op.execute(f"CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON public.{table} FOR EACH ROW EXECUTE FUNCTION public.acs_shared_immutable()")
        op.execute(f"CREATE TRIGGER immutable_history_truncate BEFORE TRUNCATE ON public.{table} FOR EACH STATEMENT EXECUTE FUNCTION public.acs_shared_immutable()")
    op.execute("CREATE TRIGGER principal_identity BEFORE UPDATE ON public.review_principals FOR EACH ROW EXECUTE FUNCTION public.acs_principal_identity()")
    op.execute("CREATE TRIGGER revision_insert BEFORE INSERT ON public.artifact_revisions FOR EACH ROW EXECUTE FUNCTION public.acs_revision_insert()")
    op.execute("CREATE TRIGGER consultation_identity BEFORE INSERT OR UPDATE ON public.consultations FOR EACH ROW EXECUTE FUNCTION public.acs_consultation_update()")


def downgrade():
    if context.is_offline_mode():
        raise RuntimeError("Shared downgrade requires online empty-table verification.")
    bind = op.get_bind()
    bind.execute(sa.text("LOCK TABLE " + ", ".join("public." + table for table in TABLES) + " IN ACCESS EXCLUSIVE MODE"))
    for table in TABLES:
        if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM public.{table})")):
            raise RuntimeError("Populated shared-schema downgrade refused.")
    for kind in ("transcript", "soap", "icd"):
        op.drop_constraint("fk_head_" + kind, "consultations", schema="public", type_="foreignkey")
    for table in reversed(TABLES):
        op.drop_table(table, schema="public")
    for function in ("acs_consultation_update", "acs_revision_insert", "acs_principal_identity", "acs_shared_immutable"):
        op.execute(f"DROP FUNCTION public.{function}()")
