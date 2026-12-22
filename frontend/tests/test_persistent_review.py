from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from streamlit.testing.v1 import AppTest

from app.schemas.review import ReviewState
from frontend import persistent_review as ui


APP = Path(__file__).resolve().parents[1] / "app.py"


def button(app, label):
    return next(widget for widget in app.button if widget.label == label)


def open_review(cid):
    app = AppTest.from_file(str(APP)).run()
    next(widget for widget in app.text_input if widget.label == "Consultation ID").set_value(str(cid))
    return button(app, "Open or reload consultation").click().run()


def test_saved_review_reopens_and_local_changes_hide_confirmation(monkeypatch):
    cid, generated, soap, suggestion, confirmed = (uuid4() for _ in range(5))
    original = dict(subjective="Generated symptoms", objective="Original findings",
                    assessment="Original assessment", plan="Original plan")
    stored = ReviewState(
        consultation_id=cid, mode="demo", version=5, generated_revision_id=generated,
        generated_soap=original, soap_revision_id=soap, edited_soap=original | {"plan": "Saved plan"},
        suggestion_revision_id=suggestion, suggestions=[{"code": "R51", "description": "Headache"}],
        icd_revision_id=confirmed, selected_codes=["R51"], finalized_revision_id=None,
        status="confirmed", can_edit=True, can_confirm=True, can_finalize=True,
    )

    def load(api, consultation_id):
        assert api.authorization == "Bearer gateway-test-credential"
        assert consultation_id == cid
        return stored

    writes = []

    def failed_save(api, consultation_id, operation, *, body, version, key):
        writes.append((consultation_id, operation, body, version, key))
        raise ui.ReviewRequestError(ui.ERRORS[412], 412)

    monkeypatch.setenv("ACS_V2_REVIEW_API_URL", "https://review.example/api/v2")
    monkeypatch.setattr(ui.st, "context", SimpleNamespace(headers={"Authorization": "Bearer gateway-test-credential"}))
    monkeypatch.setattr(ui.ReviewAPI, "load", load)
    monkeypatch.setattr(ui.ReviewAPI, "request", failed_save)

    app = open_review(cid)
    assert not app.exception
    assert [widget.value for widget in app.text_area][-1] == "Saved plan"
    assert app.multiselect[0].value == ["R51"]
    assert app.info[0].value == "Review status · ICD confirmed"
    app.segmented_control(key="theme").set_value("Light").run()
    assert any("color-scheme:light" in item.proto.body for item in app.get("html"))

    app.text_area[-1].set_value("Changed plan").run()
    assert button(app, "Confirm ICD selections").disabled
    assert all("ICD confirmed" not in info.value for info in app.info)
    next(widget for widget in app.text_input if widget.label == "Reason for SOAP edit").set_value("Review update").run()
    button(app, "Save SOAP revision").click().run()
    assert not app.exception
    assert "Another save changed" in app.error[0].value
    assert button(app, "Confirm ICD selections").disabled
    assert len(writes) == 1
    assert writes[0][0:2] == (cid, "soap-revisions")
    assert writes[0][2]["soap"]["plan"] == "Changed plan"
    assert writes[0][3] == 5

    reopened = open_review(cid)
    assert not reopened.exception
    assert reopened.text_area[-1].value == "Saved plan"
    assert reopened.multiselect[0].value == ["R51"]

    old_editor = reopened.text_area[-1].key
    ui.st.context.headers = {"Authorization": "Bearer another-test-credential"}
    reopened.run()
    assert not reopened.exception
    assert not reopened.text_area
    assert old_editor not in reopened.session_state
    assert reopened.text_input[0].value == ""

    ui.st.context.headers = {"Authorization": "Bearer gateway-test-credential"}
    reopened.run()
    reopened.text_input[0].set_value(str(cid))
    button(reopened, "Open or reload consultation").click().run()
    assert reopened.text_area[-1].value == "Saved plan"

    def expired(api, consultation_id):
        raise ui.ReviewRequestError(ui.ERRORS[401], 401)

    monkeypatch.setattr(ui.ReviewAPI, "load", expired)
    reopened.run()
    assert not reopened.exception
    assert not reopened.text_area
    assert reopened.text_input[0].value == ""
    assert "Sign in" in reopened.error[0].value


def test_configured_workspace_requires_gateway_authentication(monkeypatch):
    monkeypatch.setenv("ACS_V2_REVIEW_API_URL", "https://review.example/api/v2")
    monkeypatch.setattr(ui.st, "context", SimpleNamespace(headers={}))
    app = AppTest.from_file(str(APP)).run()
    assert not app.exception
    assert "Sign in" in app.info[0].value
    assert not app.text_input
