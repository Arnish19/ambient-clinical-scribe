import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.database.models.v2.shared import ArtifactRevision, Consultation
from app.database.models.v2.transcript import TranscriptSegmentRow
from app.domain.revisions import VersionConflict
from app.domain.soap_evidence import EVIDENCE_KEY, EvidenceError
from app.repositories.review_repository import SQLReviewRepository
from app.services.review import VerifiedIdentity
from app.services.soap.evidence_generation import generate_current_soap, load_source, publish_draft
from tests.support_review import synthetic_review


@pytest.fixture
def review(tmp_path):
    with synthetic_review(tmp_path, evidence=True) as fixture, TestClient(fixture.app) as client:
        yield fixture, client, f"/api/v2/consultations/{fixture.cid}/review"


REVIEWER = {"Authorization": "Bearer test-reviewer"}
SERVICE = VerifiedIdentity("test-issuer", "generator")


def test_authorized_review_resolves_evidence_and_outsider_cannot_read_it(review):
    _, client, path = review
    authorized = client.get(path, headers=REVIEWER)
    assert authorized.headers["cache-control"] == "no-store"
    data = authorized.json()["data"]
    linked, unsupported = data["generated_evidence"]["statements"]
    assert linked["status"] == "linked"
    assert linked["sources"][0]["text"] == data["generated_soap"]["subjective"] == "Patient: No fever."
    assert (linked["sources"][0]["start_ms"], linked["sources"][0]["end_ms"]) == (1200, 2300)
    assert unsupported["status"] == "unsupported"
    assert data["generated_soap"]["objective"] == "Not documented in transcript"
    denied = client.get(path, headers={"Authorization": "Bearer test-other"})
    assert denied.status_code == 404
    assert "No fever" not in denied.text


@pytest.mark.parametrize("foreign_consultation", [True, False])
def test_storage_scope_filters_foreign_segments_even_if_stored_draft_is_invalid(review, foreign_consultation):
    fixture, client, path = review
    with fixture.sessions.begin() as db:
        cid = fixture.other if foreign_consultation else fixture.cid
        tid = fixture.transcript if foreign_consultation else uuid4()
        foreign = TranscriptSegmentRow(
            id=uuid4(), consultation_id=cid, revision_id=tid, ordinal=0, source_index=0,
            start_ms=0, end_ms=1, text="Private foreign transcript", flags=[], quality={},
        )
        db.add(foreign)
        note = db.get(ArtifactRevision, fixture.generated)
        evidence = note.payload[EVIDENCE_KEY]
        first, second = evidence["statements"]
        note.payload = note.payload | {EVIDENCE_KEY: evidence | {
            "statements": [first | {"segment_ids": [str(foreign.id)]}, second],
        }}
    response = client.get(path, headers=REVIEWER)
    item = response.json()["data"]["generated_evidence"]["statements"][0]
    assert item["status"] == "invalid"
    assert not item["sources"]
    assert "Private foreign transcript" not in response.text


def test_generate_publish_and_fence_a_stale_retry(review):
    fixture, client, path = review
    with fixture.sessions.begin() as db:
        repo = SQLReviewRepository(db)
        with pytest.raises(EvidenceError):
            load_source(repo, fixture.cid, VerifiedIdentity("test-issuer", "reviewer"))
        source = load_source(repo, fixture.cid, SERVICE)
        prior = db.get(ArtifactRevision, fixture.generated).payload

    def chat(**request):
        assert request["model"] == "mistral:latest"
        assert request["format"]["properties"]["statements"]
        assert str(fixture.segment) in request["messages"][1]["content"]
        return {"message": {"content": json.dumps(prior[EVIDENCE_KEY])}}

    revision = generate_current_soap(fixture.sessions, fixture.cid, SERVICE, request_id=uuid4(), chat=chat)
    with fixture.sessions.begin() as db:
        with pytest.raises(VersionConflict):
            publish_draft(SQLReviewRepository(db), source, SERVICE, None, request_id=uuid4())
        assert db.get(ArtifactRevision, fixture.generated).payload == prior
    current = client.get(path, headers=REVIEWER).json()["data"]
    assert current["generated_revision_id"] == str(revision)
    assert current["suggestions"] == []
    assert current["generated_evidence"]["statements"][0]["status"] == "linked"
    with fixture.sessions.begin() as db:
        db.get(Consultation, fixture.cid).transcript_head_id = uuid4()
    stale = client.get(path, headers=REVIEWER)
    assert stale.status_code == 409
    assert "No fever" not in stale.text
