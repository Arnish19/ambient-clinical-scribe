"""Authentication and grant enforcement over real V2 routes on SQLite."""

from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
import sqlalchemy as sa

from app.database.models.v2.shared import AudioAccessGrant, ConsultationGrant
from tests.support_review import ORIGINAL, synthetic_review
from tests.support_review_auth import SyntheticReviewCredentials
from tests.v2.test_review import confirm, finish, save, state


@pytest.fixture
def stage(tmp_path):
    clock = SimpleNamespace(now=100)
    credentials = SyntheticReviewCredentials(lambda: clock.now)
    reviewer = credentials.issue("reviewer", lifetime=10)
    other = credentials.issue("other")
    with synthetic_review(tmp_path, authenticate=credentials.authenticate) as fixture:
        yield fixture, clock, reviewer, other


def client(fixture, credential=None):
    headers = {"Authorization": f"Bearer {credential}"} if credential is not None else {}
    return TestClient(fixture.app, headers=headers)


def assert_denied(response, status):
    assert response.status_code == status
    assert response.headers["Cache-Control"] == "no-store"
    if status == 401:
        assert response.headers["WWW-Authenticate"] == "Bearer"
    assert "data" not in response.json()
    assert all(value not in response.text for value in ORIGINAL.values())
    assert "%PDF-" not in response.text


def test_expiry_blocks_reads_mutations_replays_and_pdf(stage):
    fixture, clock, token, other = stage
    path = f"/api/v2/consultations/{fixture.cid}"
    with client(fixture, token) as active:
        before = state(active, path)
        saved = save(active, path, before, key="same-save")
        assert saved.status_code == 201
        assert save(active, path, before, key="same-save").json()["meta"]["replayed"]
        assert confirm(active, path, state(active, path)).status_code == 201
        ready = state(active, path)
        result = finish(active, path, ready)
        assert result.status_code == 201
        pdf = f"{path}/review-finalizations/{result.json()['data']['revision_id']}/pdf"
        authorized = active.get(pdf)
        assert authorized.status_code == 200
        assert authorized.headers["Cache-Control"] == "no-store"
        assert authorized.headers["X-Content-Type-Options"] == "nosniff"
        assert authorized.content.startswith(b"%PDF-")

        with client(fixture) as missing, client(fixture, "test-reviewer") as invalid, client(fixture, other) as outsider:
            assert_denied(missing.get(f"{path}/review"), 401)
            assert_denied(invalid.get(pdf), 401)
            assert_denied(outsider.get(pdf), 404)
            substituted = pdf.replace(str(fixture.cid), str(fixture.other))
            assert_denied(outsider.get(substituted), 404)
        clock.now = 110
        assert_denied(active.get(f"{path}/review"), 401)
        assert_denied(save(active, path, before, key="same-save"), 401)
        assert_denied(confirm(active, path, ready), 401)
        assert_denied(finish(active, path, ready), 401)
        assert_denied(active.get(pdf), 401)


def test_grant_revocation_applies_to_existing_credential_and_receipt(stage):
    fixture, _, token, _ = stage
    path = f"/api/v2/consultations/{fixture.cid}"
    with client(fixture, token) as active:
        before = state(active, path)
        assert save(active, path, before, key="before-revocation").status_code == 201
        assert confirm(active, path, state(active, path)).status_code == 201
        ready = state(active, path)
        result = finish(active, path, ready, key="final-before-revocation")
        assert result.status_code == 201
        pdf = f"{path}/review-finalizations/{result.json()['data']['revision_id']}/pdf"
        with fixture.sessions.begin() as db:
            db.execute(sa.delete(ConsultationGrant).where(
                ConsultationGrant.consultation_id == fixture.cid,
                ConsultationGrant.principal_id == fixture.reviewer,
                ConsultationGrant.permission.in_(["edit", "review", "approve"]),
            ))
        assert_denied(save(active, path, before, key="before-revocation"), 403)
        assert_denied(confirm(active, path, ready), 403)
        assert_denied(finish(active, path, ready, key="final-before-revocation"), 403)
        assert not any(state(active, path)[flag] for flag in ("can_edit", "can_confirm", "can_finalize"))
        assert active.get(pdf).status_code == 200  # PDF uses read access, independently of approval.
        with fixture.sessions.begin() as db:
            db.execute(sa.delete(AudioAccessGrant).where(AudioAccessGrant.principal_id == fixture.reviewer))
        assert_denied(active.get(f"{path}/review"), 404)
        assert_denied(active.get(pdf), 404)
