"""Exercise the authorized API across independent sessions on an offline SQL stand-in."""
import subprocess
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from tests.support_review import EDITED, ORIGINAL, synthetic_review


@pytest.fixture
def review(tmp_path):
    with synthetic_review(tmp_path) as fixture:
        def client(token="test-reviewer"):
            return TestClient(fixture.app, headers={"Authorization": f"Bearer {token}"})

        yield (client, f"/api/v2/consultations/{fixture.cid}", f"/api/v2/consultations/{fixture.other}",
               fixture.generated, fixture.icd)


def state(client, path):
    response = client.get(f"{path}/review")
    assert response.status_code == 200
    return response.json()["data"]


def command(client, path, operation, version, body, *, key=None):
    return client.post(f"{path}/{operation}", json=body,
                       headers={"If-Match": f'"{version}"', "Idempotency-Key": key or str(uuid4())})


def save(client, path, before, soap=EDITED, **options):
    return command(client, path, "soap-revisions", before["version"],
                   {"base_revision_id": before["soap_revision_id"],
                    "generated_revision_id": before["generated_revision_id"],
                    "soap": soap, "edit_reason": "Synthetic review"}, **options)


def confirm(client, path, before, codes=("R51",), **options):
    return command(client, path, "icd-confirmations", before["version"],
                   {"soap_revision_id": before["soap_revision_id"],
                    "suggestion_revision_id": before["suggestion_revision_id"],
                    "selected_codes": list(codes)}, **options)


def test_save_and_reload_exact_review_in_new_session(review):
    client, path, _, generated, _ = review
    with client() as first:
        before = state(first, path)
        saved = save(first, path, before)
        assert saved.status_code == 201
        assert confirm(first, path, state(first, path)).status_code == 201
    with client() as reopened:
        restored = state(reopened, path)
        assert restored["edited_soap"] == EDITED
        assert restored["generated_soap"] == ORIGINAL
        assert restored["generated_revision_id"] == str(generated)
        assert restored["soap_revision_id"] == saved.json()["data"]["revision_id"]
        assert restored["selected_codes"] == ["R51"]
        assert restored["status"] == "confirmed"
        assert restored["version"] == 6


def finish(client, path, before, **options):
    return command(client, path, "review-finalizations", before["version"],
                   {"soap_revision_id": before["soap_revision_id"],
                    "icd_revision_id": before["icd_revision_id"], "attestation": True}, **options)


def test_conflict_keeps_history_and_confirmation_requires_current_soap(review):
    client, path, _, generated, _ = review
    with client() as browser:
        base = state(browser, path)
        saved = save(browser, path, base).json()["data"]["revision_id"]
        assert save(browser, path, base, ORIGINAL).status_code == 412
        current = state(browser, path)
        forged = current | {"soap_revision_id": str(generated)}
        assert save(browser, path, forged, ORIGINAL).status_code == 409
        stale_source = current | {"generated_revision_id": str(uuid4())}
        assert save(browser, path, stale_source, ORIGINAL).status_code == 409
        assert confirm(browser, path, current).status_code == 201
        confirmed = state(browser, path)
        assert save(browser, path, confirmed, EDITED | {"plan": "A newer edited plan"}).status_code == 201
        draft = state(browser, path)
        assert draft["status"] == "draft"
        assert draft["selected_codes"] == []
        assert draft["icd_revision_id"] is None
        assert confirm(browser, path, confirmed).status_code == 412
        assert browser.get(f"{path}/soap-revisions/{saved}").json()["data"]["soap"] == EDITED
        assert confirm(browser, path, draft, ()).status_code == 201
        assert state(browser, path)["status"] == "confirmed"
        assert state(browser, path)["selected_codes"] == []
        old_icd = browser.get(f"{path}/icd-revisions/{confirmed['icd_revision_id']}")
        assert old_icd.json()["data"]["selected_codes"] == ["R51"]


def test_replay_and_fresh_no_op_do_not_create_duplicates(review):
    client, path, _, _, _ = review
    with client() as browser:
        base = state(browser, path)
        key = "retry-after-lost-reply"
        first = save(browser, path, base, key=key)
        replay = save(browser, path, base, key=key)
        assert replay.status_code == first.status_code == 201
        assert replay.headers["ETag"] == first.headers["ETag"]
        assert replay.json()["data"] == first.json()["data"]
        assert replay.json()["meta"]["replayed"] is True
        assert save(browser, path, base, ORIGINAL, key=key).status_code == 422
        draft = state(browser, path)
        assert confirm(browser, path, draft).status_code == 201
        confirmed = state(browser, path)
        assert save(browser, path, confirmed).status_code == 200
        assert confirm(browser, path, confirmed).status_code == 200
        assert state(browser, path) == confirmed


def test_cross_consultation_and_clinician_entitlement(review):
    client, path, other, generated, _ = review
    with client() as browser, client("test-other") as outsider, client("test-no-entitlement") as unentitled:
        base = state(browser, path)
        assert outsider.get(f"{path}/review").status_code == 404
        assert save(outsider, path, base).status_code == 404
        assert confirm(outsider, path, base).status_code == 404
        assert browser.get(f"{other}/soap-revisions/{generated}").status_code == 404
        assert outsider.get(f"{other}/soap-revisions/{generated}").status_code == 404
        assert confirm(browser, path, base, ("R99",)).status_code == 422
        assert confirm(browser, path, base).status_code == 201
        confirmed = state(browser, path)
        assert finish(unentitled, path, confirmed).status_code == 403
        assert finish(outsider, path, confirmed).status_code == 404
        assert state(browser, path)["status"] == "confirmed"


def test_requires_verified_identity_and_sanitizes_invalid_input(review):
    client, path, _, _, _ = review
    with client("unknown") as anonymous, client() as authorized:
        res = anonymous.get(f"{path}/review", headers={"X-Reviewer": "reviewer"})
        assert res.status_code == 401
        base = state(authorized, path)
        malformed = command(authorized, path, "soap-revisions", base["version"],
                            {"soap": {"subjective": ["private invalid note"]}})
        assert malformed.status_code == 422
        assert "private invalid note" not in malformed.text
        assert malformed.headers["Cache-Control"] == "no-store"


def test_pdf_is_exact_authorized_current_finalization(review, monkeypatch):
    client, path, other, _, _ = review
    with client() as browser, client("test-other") as outsider:
        assert save(browser, path, state(browser, path)).status_code == 201
        draft = state(browser, path)
        assert browser.get(f"{path}/review-finalizations/{draft['soap_revision_id']}/pdf").status_code == 404
        wrong = draft | {"icd_revision_id": str(uuid4())}
        assert finish(browser, path, wrong).status_code == 409
        assert confirm(browser, path, draft).status_code == 201
        # A valid UUID can look like a numeric literal to SQLite.
        with monkeypatch.context() as patch:
            patch.setattr("app.services.review.uuid4", lambda: UUID("12345678-0000-4000-8000-000000000001"))
            final = finish(browser, path, state(browser, path))
        assert final.status_code == 201
        rid = final.json()["data"]["revision_id"]
        current = state(browser, path)
        assert current["status"] == "finalized"
        assert current["finalized_revision_id"] == rid
        endpoint = f"{path}/review-finalizations/{rid}/pdf"
        pdf = browser.get(endpoint)
        assert pdf.status_code == 200
        assert pdf.headers["Content-Type"] == "application/pdf"
        extracted = subprocess.run(["pdftotext", "-", "-"], input=pdf.content, capture_output=True, check=True)
        text = extracted.stdout.decode()
        assert rid in text
        assert path.rsplit("/", 1)[-1] in text
        for section in EDITED.values():
            assert section in text
        assert "R51 — Headache" in text
        for unwanted in (*ORIGINAL.values(), "R05", "Cough"):
            assert unwanted not in text
        assert browser.get(f"{other}/review-finalizations/{rid}/pdf").status_code == 404
        assert outsider.get(endpoint).status_code == 404
        assert save(browser, path, current, EDITED | {"plan": "Changed after finalization"}).status_code == 201
        assert browser.get(endpoint).status_code == 409
        historical = browser.get(f"{path}/review-finalizations/{rid}").json()["data"]
        assert historical["current"] is False
        assert historical["soap"] == EDITED
        assert state(browser, path)["finalized_revision_id"] is None


def test_updated_icd_selection_requires_new_finalization(review):
    client, path, _, _, _ = review
    with client() as browser:
        assert confirm(browser, path, state(browser, path), ("R05", "R51")).status_code == 201
        before = state(browser, path)
        original = finish(browser, path, before).json()["data"]["revision_id"]
        assert confirm(browser, path, state(browser, path), ("R51",)).status_code == 201
        changed = state(browser, path)
        assert changed["soap_revision_id"] == before["soap_revision_id"]
        assert changed["icd_revision_id"] != before["icd_revision_id"]
        assert changed["selected_codes"] == ["R51"]
        assert changed["status"] == "confirmed"
        assert changed["finalized_revision_id"] is None
        assert browser.get(f"{path}/review-finalizations/{original}/pdf").status_code == 409
        assert finish(browser, path, changed | {"icd_revision_id": before["icd_revision_id"]}).status_code == 409
        assert finish(browser, path, changed).status_code == 201


def test_transaction_rolls_back_head_and_revision_if_receipt_write_fails(review, monkeypatch):
    from app.database.models.v2.shared import MutationReceipt
    from app.repositories.review_repository import SQLReviewRepository

    client, path, _, _, _ = review
    append = SQLReviewRepository.append

    def fail_receipt(self, record):
        if isinstance(record, MutationReceipt):
            raise sa.exc.SQLAlchemyError("forced write failure")
        return append(self, record)

    with client() as browser:
        before = state(browser, path)
        with monkeypatch.context() as patch:
            patch.setattr(SQLReviewRepository, "append", fail_receipt)
            assert save(browser, path, before).status_code == 503
        assert state(browser, path) == before
        assert save(browser, path, before).status_code == 201
