"""Store ordered ICD suggestions and confirmation decisions in V2 revisions."""
from alembic import op

revision = "0030_review_icd_items"
down_revision = "002b5_attempt_execution"
branch_labels = None
depends_on = None

TABLE = """CREATE TABLE public.icd_revision_items (
    revision_id UUID NOT NULL,
    consultation_id UUID NOT NULL,
    ordinal INTEGER NOT NULL,
    kind VARCHAR(16) DEFAULT 'icd' NOT NULL,
    code VARCHAR(16) NOT NULL,
    description TEXT NOT NULL,
    decision VARCHAR(16) NOT NULL,
    decided_by UUID REFERENCES public.review_principals (id) ON DELETE RESTRICT,
    PRIMARY KEY (revision_id, ordinal),
    CONSTRAINT fk_icd_item_revision FOREIGN KEY (revision_id, consultation_id, kind)
        REFERENCES public.artifact_revisions (id, consultation_id, kind) ON DELETE RESTRICT,
    CONSTRAINT uq_icd_item_code UNIQUE (revision_id, code),
    CONSTRAINT ck_icd_item_identity CHECK (kind = 'icd' AND ordinal >= 0),
    CONSTRAINT ck_icd_item_decision CHECK (
        (decision = 'pending' AND decided_by IS NULL) OR
        (decision IN ('accepted', 'rejected') AND decided_by IS NOT NULL)
    )
)"""

INSERT_GUARD = """CREATE FUNCTION public.acs_icd_item_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE head_id uuid; head_sequence bigint; item_sequence bigint; item_origin text;
BEGIN
    SELECT icd_head_id INTO head_id FROM public.consultations
        WHERE id = NEW.consultation_id FOR UPDATE;
    SELECT sequence, origin INTO item_sequence, item_origin FROM public.artifact_revisions
        WHERE id = NEW.revision_id AND consultation_id = NEW.consultation_id AND kind = 'icd';
    SELECT sequence INTO head_sequence FROM public.artifact_revisions WHERE id = head_id;
    IF item_sequence IS NULL OR item_sequence <= coalesce(head_sequence, 0)
       OR (NEW.decision = 'pending' AND item_origin <> 'ai')
       OR (NEW.decision <> 'pending' AND item_origin <> 'human') THEN
        RAISE EXCEPTION 'ICD decision must precede publication and match revision origin' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$"""


def upgrade():
    op.execute(TABLE)
    op.execute(INSERT_GUARD)
    op.execute("""CREATE TRIGGER icd_item_insert BEFORE INSERT ON public.icd_revision_items
                  FOR EACH ROW EXECUTE FUNCTION public.acs_icd_item_insert()""")
    op.execute("""CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON public.icd_revision_items
                  FOR EACH ROW EXECUTE FUNCTION public.acs_shared_immutable()""")
    op.execute("""CREATE TRIGGER immutable_history_truncate BEFORE TRUNCATE ON public.icd_revision_items
                  FOR EACH STATEMENT EXECUTE FUNCTION public.acs_shared_immutable()""")


def downgrade():
    op.execute("LOCK TABLE public.icd_revision_items IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM public.icd_revision_items)
           OR EXISTS (SELECT 1 FROM public.mutation_receipts
                      WHERE route_scope IN ('soap-revisions', 'icd-confirmations', 'review-finalizations'))
        THEN
            RAISE EXCEPTION 'Cannot downgrade populated consultation review storage' USING ERRCODE = '23514';
        END IF;
    END $$""")
    op.drop_table("icd_revision_items", schema="public")
    op.execute("DROP FUNCTION public.acs_icd_item_insert()")
