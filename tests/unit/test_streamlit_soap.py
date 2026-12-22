from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
from requests import HTTPError, Response
from streamlit.testing.v1 import AppTest

from app.database.enums import AudioStatus
from app.schemas.audio import AudioUploadResponse
from app.schemas.icd import ICDResponse
from app.schemas.soap import SOAPResponse
from app.schemas.transcript import TranscriptResponse
from frontend import api
from frontend.app import generate_soap, transcribe

AUDIO_ID = UUID(int=1)
NEXT_AUDIO_ID = UUID(int=2)
TRANSCRIPT_ID = UUID(int=3)
CREATED = datetime(2026, 11, 23, tzinfo=timezone.utc)
TRANSCRIPT = "Synthetic speech."
ASSESSMENT = "Possible pulmonary embolism."
SOAP = {
    "subjective": "Patient reports chest pain.",
    "objective": "Not documented in transcript",
    "assessment": ASSESSMENT,
    "plan": "Not documented in transcript",
}
FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


def uploaded(audio_id):
    return AudioUploadResponse(
        id=audio_id, original_filename="synthetic.wav", stored_filename=f"{audio_id}.wav",
        content_type="audio/wav", file_size=9, status=AudioStatus.UPLOADED, created_at=CREATED,
    ).model_dump(mode="json")


def http_error(status):
    response = Response()
    response.status_code = status
    return HTTPError("synthetic upstream error", response=response)


@pytest.fixture
def dashboard(monkeypatch):
    responses = {
        "upload_audio": uploaded(AUDIO_ID),
        "generate_transcript": TranscriptResponse(
            id=TRANSCRIPT_ID, audio_id=AUDIO_ID, transcript=TRANSCRIPT, language="en", created_at=CREATED,
        ).model_dump(mode="json"),
        "generate_soap": SOAPResponse(
            id=UUID(int=4), transcript_id=TRANSCRIPT_ID, soap_json=SOAP, created_at=CREATED,
        ).model_dump(mode="json"),
        "generate_icd": ICDResponse(
            assessment=ASSESSMENT, normalized_diagnoses=[], recommendations=[],
        ).model_dump(mode="json"),
        "download_report": b"%PDF-1.4\nsynthetic fixture",
    }
    for method, result in responses.items():
        monkeypatch.setattr(api, method, Mock(return_value=result))
    app = AppTest.from_file(FRONTEND / "app.py", default_timeout=5).run()
    app.file_uploader(key="recording").upload("synthetic.wav", b"synthetic", "audio/wav").run()
    click(app, "upload")
    return app


def click(app, key):
    app.button(key=key).click().run()
    assert not app.exception


def progress(app):
    return app.get("progress")[0].proto.value


def generate_stored_report(app):
    for key in ("transcript", "soap", "icd", "pdf"):
        click(app, key)


def test_soap_success_badge_and_note_update_on_first_click(dashboard):
    click(dashboard, "transcript")
    click(dashboard, "soap")

    api.generate_soap.assert_called_once_with(str(AUDIO_ID))
    assert progress(dashboard) == 60
    assert dashboard.text_area[2].value == ASSESSMENT


def test_soap_502_requires_explicit_retry(dashboard):
    click(dashboard, "transcript")
    api.generate_soap.side_effect = [http_error(502), api.generate_soap.return_value]

    click(dashboard, "soap")

    assert dashboard.error
    assert progress(dashboard) == 40
    assert not dashboard.text_area
    assert dashboard.button(key="icd").disabled
    dashboard.run()
    api.generate_soap.assert_called_once_with(str(AUDIO_ID))
    click(dashboard, "soap")
    assert dashboard.text_area[2].value == ASSESSMENT


@pytest.mark.parametrize("upload_fails", [False, True])
def test_upload_changes_state_only_on_success(dashboard, upload_fails):
    generate_stored_report(dashboard)
    consultation = dashboard.session_state.consultation
    if upload_fails:
        api.upload_audio.side_effect = http_error(500)
    else:
        api.upload_audio.return_value = uploaded(NEXT_AUDIO_ID)

    dashboard.file_uploader(key="recording").upload("replacement.wav", b"new audio", "audio/wav").run()
    click(dashboard, "upload")

    active = dashboard.session_state.consultation
    if upload_fails:
        assert active is consultation
        assert active.pdf and active.icd_review and active.soap_review and active.transcript
    else:
        assert active.audio_id == str(NEXT_AUDIO_ID)
        assert active.transcript is active.soap_review is active.icd_review is active.pdf is None
    assert bool(dashboard.error) == upload_fails


@pytest.mark.parametrize(("operation", "request_name", "keeps_transcript"), [
    (transcribe, "generate_transcript", False),
    (generate_soap, "generate_soap", True),
])
def test_failed_upstream_replacement_clears_dependent_state(
    dashboard, operation, request_name, keeps_transcript,
):
    generate_stored_report(dashboard)
    consultation = dashboard.session_state.consultation
    request = getattr(api, request_name)
    request.reset_mock()
    request.side_effect = http_error(500)

    # A completed V1 stage has no retry button. Check the action boundary itself.
    with pytest.raises(HTTPError):
        operation(consultation)
    dashboard.run()

    assert consultation.audio_id == str(AUDIO_ID)
    assert consultation.transcript_id == (str(TRANSCRIPT_ID) if keeps_transcript else None)
    assert consultation.transcript == (TRANSCRIPT if keeps_transcript else None)
    assert consultation.soap is consultation.soap_review is consultation.icd_review is None
    assert consultation.icd is consultation.pdf is consultation.reviewed_export is None
    assert dashboard.button(key="soap").disabled == (not keeps_transcript)
    assert dashboard.button(key="icd").disabled
    assert not dashboard.text_area and not dashboard.get("download_button")
    request.assert_called_once_with(str(AUDIO_ID))


def test_successful_transcription_unlocks_soap_then_icd(dashboard):
    assert dashboard.button(key="soap").disabled

    click(dashboard, "transcript")
    assert progress(dashboard) == 40
    assert TRANSCRIPT in [text.value for text in dashboard.text]
    assert not dashboard.button(key="soap").disabled
    assert dashboard.button(key="icd").disabled

    click(dashboard, "soap")
    assert not dashboard.button(key="icd").disabled


def test_edit_refresh_requires_new_selection_and_confirmation(dashboard):
    first = {"code": "R51", "description": "Headache"}
    second = {"code": "R05", "description": "Cough"}
    api.generate_icd.side_effect = [
        {"assessment": "Headache.", "recommendations": [first]},
        {"assessment": "Headache.", "recommendations": [first]},
        {"assessment": "Cough.", "recommendations": [second]},
    ]
    click(dashboard, "transcript")
    click(dashboard, "soap")
    dashboard.text_area[2].set_value("Headache.").run()
    click(dashboard, "icd")
    api.generate_icd.assert_called_once_with(str(AUDIO_ID), assessment="Headache.")
    consultation = dashboard.session_state.consultation
    old = consultation.icd_review
    dashboard.checkbox[0].check().run()
    click(dashboard, old.key("confirm"))
    assert old.is_confirmed(consultation.soap_review.revision)
    dashboard.text_area[2].set_value("Cough.").run()
    assert not old.is_confirmed(consultation.soap_review.revision)
    assert dashboard.button(key=old.key("confirm")).disabled
    click(dashboard, "icd_refresh")
    assert dashboard.error and dashboard.button(key=old.key("confirm")).disabled
    click(dashboard, "icd_refresh")
    api.generate_icd.assert_called_with(str(AUDIO_ID), assessment="Cough.")
    current = consultation.icd_review
    assert set(current.suggestions) == {"R05"} and not current.selected
    assert not dashboard.checkbox[0].value
    dashboard.checkbox[0].check().run()
    assert not current.is_confirmed(consultation.soap_review.revision)
    click(dashboard, current.key("confirm"))
    assert current.is_confirmed(consultation.soap_review.revision)
