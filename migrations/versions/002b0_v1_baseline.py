"""Frozen V1 baseline. No V2 tables, backfills, defaults or legacy adoption."""
from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "002b0_v1_baseline"
down_revision = None
branch_labels = None
depends_on = None


def timestamps():
    return [sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False)]


def upgrade():
    status = postgresql.ENUM("UPLOADED", "TRANSCRIBING", "COMPLETED", "FAILED",
                             name="audiostatus", schema="public", create_type=False)
    status.create(op.get_bind(), checkfirst=False)
    op.create_table(
        "audio_files",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("stored_filename", sa.String(255), nullable=False),
        sa.Column("file_path", sa.String(500), nullable=False),
        sa.Column("file_size", sa.BigInteger(), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("status", status, nullable=False),
        *timestamps(), sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("stored_filename"), schema="public",
    )
    op.create_table(
        "transcripts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("audio_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("transcript", sa.Text(), nullable=False),
        sa.Column("language", sa.String(), nullable=False),
        *timestamps(), sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["audio_id"], ["public.audio_files.id"]),
        sa.UniqueConstraint("audio_id"), schema="public",
    )
    op.create_table(
        "soap_notes",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("transcript_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("soap_json", postgresql.JSONB(), nullable=False),
        *timestamps(), sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["transcript_id"], ["public.transcripts.id"]),
        sa.UniqueConstraint("transcript_id"), schema="public",
    )


def downgrade():
    # Offline SQL cannot determine whether data exists: never emit destructive SQL.
    if context.is_offline_mode():
        raise RuntimeError("Baseline downgrade requires online empty-table verification.")
    bind = op.get_bind()
    # Lock all three before testing; prevents a concurrent insert after the check.
    bind.execute(sa.text("LOCK TABLE public.audio_files, public.transcripts, "
                         "public.soap_notes IN ACCESS EXCLUSIVE MODE"))
    for table in ("audio_files", "transcripts", "soap_notes"):
        if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM public.{table})")):
            raise RuntimeError("Populated baseline downgrade refused.")
    for table in ("soap_notes", "transcripts", "audio_files"):
        op.drop_table(table, schema="public")
    postgresql.ENUM(name="audiostatus", schema="public").drop(bind, checkfirst=False)
