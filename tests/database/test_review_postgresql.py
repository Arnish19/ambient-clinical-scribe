"""Synthetic review storage checks for the guarded disposable database."""
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from time import monotonic, sleep
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy.orm import sessionmaker

from app.database.models.v2.review import ICDRevisionItem
from app.database.models.v2.shared import (
    ArtifactRevision, AudioAccessGrant, Consultation, ConsultationGrant, MutationReceipt,
)
from app.domain.revisions import VersionConflict
from app.domain.soap_evidence import EvidenceDraft, Statement
from app.domain.transcript_persistence import build_machine_bundle
from app.repositories.review_repository import SQLReviewRepository
from app.schemas.review import FinalizeReview, ICDConfirmation, SOAPEdit
from app.services.review import ConsultationReview, ReviewError, VerifiedIdentity
from app.services.soap.evidence_generation import generate_current_soap, load_source, publish_draft
from migrations.preflight import EXECUTION, REVIEW
from migrations.safety import TEST_DATABASE, engine_for, target_url, verify_connection
from migrations.workflow import run_migration
from tests.database.test_migrations import catalog, migration_connection  # noqa: F401
from tests.database.test_shared import revision_values, seed
from tests.database.test_transcript_persistence import append
from tests.support_review import EDITED
from tests.v2.test_transcript_persistence import context, evidence, transcript

pytestmark = pytest.mark.database


def head(connection):
    return MigrationContext.configure(
        connection, opts={"version_table_schema": "public"}
    ).get_current_heads()


def seed_transcript(connection):
    cid, human, machine = seed(connection)
    audio = connection.scalar(sa.select(Consultation.audio_id).where(Consultation.id == cid))
    for actor, permissions in [(human, ("read", "edit", "review", "approve")), (machine, ("read", "edit"))]:
        connection.execute(sa.insert(AudioAccessGrant).values(audio_id=audio, principal_id=actor, permission="read"))
        connection.execute(sa.insert(ConsultationGrant), [
            dict(consultation_id=cid, principal_id=actor, permission=permission) for permission in permissions
        ])
    bundle = build_machine_bundle(transcript((1200, 2300, "Patient: No fever.")),
                                  revision=context(consultation_id=cid, principal_id=machine),
                                  source=evidence(audio_id=audio))
    append(connection, bundle)
    tid = bundle.revision.revision_id
    connection.execute(sa.update(Consultation).where(Consultation.id == cid).values(
        transcript_head_id=tid, version=2))
    return cid, human, machine, tid


def seed_suggestions(connection, cid, machine, tid, soap):
    provenance = connection.scalar(sa.select(ArtifactRevision.provenance).where(ArtifactRevision.id == tid))
    revision = revision_values(cid, machine, kind="icd", source_transcript_id=tid,
                               source_soap_id=soap, provenance=provenance)
    connection.execute(sa.insert(ArtifactRevision).values(**revision))
    item = dict(revision_id=revision["id"], consultation_id=cid, ordinal=0,
                code="R51", description="Headache", decision="pending")
    connection.execute(sa.insert(ICDRevisionItem).values(**item))
    connection.execute(sa.insert(ICDRevisionItem).values(**(item | dict(ordinal=1, code="R05", description="Cough"))))
    connection.execute(sa.update(Consultation).where(Consultation.id == cid).values(
        icd_head_id=revision["id"], version=Consultation.version + 1))
    return revision["id"]


def test_review_upgrade_and_downgrade(migration_connection):
    connection = migration_connection
    run_migration(connection, os.environ, "upgrade", target=EXECUTION)
    before = catalog(connection)
    run_migration(connection, os.environ, "upgrade", target=REVIEW)
    assert head(connection) == (REVIEW,)
    fk, = [key for key in sa.inspect(connection).get_foreign_keys("icd_revision_items", schema="public")
           if key["name"] == "fk_icd_item_revision"]
    assert fk["constrained_columns"] == ["revision_id", "consultation_id", "kind"]
    assert fk["referred_table"] == "artifact_revisions"
    assert fk["referred_columns"] == ["id", "consultation_id", "kind"]
    run_migration(connection, os.environ, "downgrade", target=EXECUTION)
    assert head(connection) == (EXECUTION,)
    assert catalog(connection) == before


@pytest.fixture
def sessions(request):
    if (not request.config.getoption("--run-database")
            or os.environ.get("ACS_MIGRATION_TEST_REVIEW_COMMITTED") != TEST_DATABASE):
        pytest.skip("Committed review fixtures require a separate disposable opt-in")
    engine = engine_for(target_url(os.environ))
    try:
        with engine.begin() as connection:
            verify_connection(connection)
            assert head(connection) == (REVIEW,)
        yield sessionmaker(engine)
    finally:
        engine.dispose()


def test_committed_review_evidence_concurrency_and_finalized_pdf(sessions, monkeypatch):
    with sessions.begin() as db:
        cid, human, machine, tid = seed_transcript(db.connection())
        foreign, outsider, _ = seed(db.connection())
    clinician = VerifiedIdentity("synthetic", str(human), True)
    service = VerifiedIdentity("synthetic", str(machine))
    with sessions.begin() as db:
        source = load_source(SQLReviewRepository(db), cid, service)
    segment, = source.segments
    draft = EvidenceDraft(consultation_id=cid, transcript_revision_id=tid, statements=[
        Statement(id="s1", section="subjective", text=segment.text, segment_ids=[segment.id]),
    ])
    soap = generate_current_soap(sessions, cid, service, request_id=uuid4(),
                                 chat=lambda **_: {"message": {"content": draft.model_dump_json()}})
    with sessions.begin() as db:
        with pytest.raises(VersionConflict):
            publish_draft(SQLReviewRepository(db), source, service, draft, request_id=uuid4())
        icd = seed_suggestions(db.connection(), cid, machine, tid, soap)

    with sessions.begin() as db:
        initial = ConsultationReview(SQLReviewRepository(db), cid, clinician).state()
        linked, = initial.generated_evidence.statements
        assert linked.sources[0].text == "Patient: No fever."
        assert (linked.sources[0].start_ms, linked.sources[0].end_ms) == (1200, 2300)
        with pytest.raises(ReviewError) as error:
            ConsultationReview(SQLReviewRepository(db), cid, VerifiedIdentity("synthetic", str(outsider)))
        assert error.value.status == 404
        with pytest.raises(ReviewError) as error:
            ConsultationReview(SQLReviewRepository(db), foreign, clinician)
        assert error.value.status == 404

    body = SOAPEdit(base_revision_id=soap, generated_revision_id=soap, soap=EDITED, edit_reason="Synthetic")
    operation = "soap-revisions"
    pid = Queue()
    def contend():
        with sessions.begin() as db:
            pid.put(db.scalar(sa.select(sa.func.pg_backend_pid())))
            reviewer = ConsultationReview(SQLReviewRepository(db), cid, clinician, write=True)
            with pytest.raises(VersionConflict):
                reviewer.mutate(operation, body, initial.version, "task007-contender", uuid4())

    def force_receipt_failure(self, record):
        if isinstance(record, MutationReceipt):
            raise sa.exc.SQLAlchemyError("Synthetic receipt failure")
        return append_record(self, record)

    append_record = SQLReviewRepository.append
    with monkeypatch.context() as patch:
        patch.setattr(SQLReviewRepository, "append", force_receipt_failure)
        with pytest.raises(sa.exc.SQLAlchemyError, match="Synthetic receipt failure"), sessions.begin() as db:
            reviewer = ConsultationReview(SQLReviewRepository(db), cid, clinician, write=True)
            reviewer.mutate(operation, body, initial.version, "task007-retry", uuid4())

    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions.begin() as db:
            reviewer = ConsultationReview(SQLReviewRepository(db), cid, clinician, write=True)
            assert reviewer.state() == initial
            winner_pid = db.scalar(sa.select(sa.func.pg_backend_pid()))
            contender = pool.submit(contend)
            contender_pid = pid.get(timeout=3)
            deadline = monotonic() + 3
            while winner_pid not in db.scalar(sa.select(sa.func.pg_blocking_pids(contender_pid))):
                assert monotonic() < deadline, "Contender never blocked on the consultation row"
                sleep(0.01)
            edited, version, status, replay = reviewer.mutate(operation, body, initial.version, "task007-retry", uuid4())
            assert (version, status, replay) == (initial.version + 1, 201, False)
        contender.result(timeout=5)
    with sessions.begin() as db:
        reviewer = ConsultationReview(SQLReviewRepository(db), cid, clinician, write=True)
        assert reviewer.mutate(operation, body, initial.version, "task007-retry", uuid4()) == (
            str(edited), version, 201, True)
        confirmed, version, _, _ = reviewer.mutate("icd-confirmations", ICDConfirmation(
            soap_revision_id=edited, suggestion_revision_id=icd, selected_codes=["R51"]), version,
            "task007-confirm", uuid4())
    with sessions.begin() as db:
        reviewer = ConsultationReview(SQLReviewRepository(db), cid, clinician, write=True)
        final, _, status, _ = reviewer.mutate("review-finalizations", FinalizeReview(
            soap_revision_id=edited, icd_revision_id=confirmed, attestation=True), version,
            "task007-finalize", uuid4())
        assert status == 201
    with sessions.begin() as db:
        reviewer = ConsultationReview(SQLReviewRepository(db), cid, clinician)
        pdf = reviewer.finalized_pdf(final)
        selected = reviewer.finalized_document(final).selected_icd
        assert [item.code for item in selected] == ["R51"]
        extracted = subprocess.run(["pdftotext", "-", "-"], input=pdf, capture_output=True,
                                   check=True, timeout=5).stdout.decode()
        assert all(value in extracted for value in (*EDITED.values(), str(final), str(cid), "R51 — Headache"))
        assert "R05" not in extracted and "Patient: No fever." not in extracted
        sealed = sa.insert(ICDRevisionItem).values(
            revision_id=icd, consultation_id=cid, ordinal=2, code="R99", description="Synthetic", decision="pending")
        foreign_item = sa.insert(ICDRevisionItem).values(
            revision_id=icd, consultation_id=foreign, ordinal=2, code="R99", description="Synthetic", decision="pending")
        for statement in (
            sealed, foreign_item,
            sa.update(ICDRevisionItem).where(ICDRevisionItem.revision_id == icd).values(description="Changed"),
            sa.delete(ICDRevisionItem).where(ICDRevisionItem.revision_id == icd),
            sa.text("TRUNCATE public.icd_revision_items"),
        ):
            with pytest.raises(sa.exc.IntegrityError) as rejected, db.begin_nested():
                db.execute(statement)
            assert rejected.value.orig.pgcode == "23514"
    with sessions.begin() as db:
        db.execute(sa.delete(AudioAccessGrant).where(AudioAccessGrant.principal_id == human))
    with sessions.begin() as db, pytest.raises(ReviewError) as error:
        ConsultationReview(SQLReviewRepository(db), cid, clinician)
    assert error.value.status == 404

    with sessions.begin() as db:
        with pytest.raises(CommandError, match="sqlstate=23514"), db.begin_nested():
            run_migration(db.connection(), os.environ, "downgrade", target=EXECUTION)
        assert head(db.connection()) == (REVIEW,)
