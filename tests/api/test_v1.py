import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest


def test_root(client, v1):
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {
        "message": f"Welcome to {v1.config.settings.APP_NAME}",
        "version": v1.config.settings.APP_VERSION, "docs": "/docs",
    }


def test_health(client):
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "API is healthy.",
                               "data": {"service": "Ambient Clinical Scribe", "status": "healthy"}}


def test_openapi_exposes_all_six_application_routes(client):
    response = client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    expected = {
        "/api/v1/health": "get", "/api/v1/audio/upload": "post",
        "/api/v1/transcript/{audio_id}": "post", "/api/v1/soap/{audio_id}": "post",
        "/api/v1/icd/{audio_id}": "post", "/api/v1/report/{audio_id}": "get",
    }
    assert {path for path in paths if path.startswith("/api/v1/")} == set(expected)
    for path, method in expected.items():
        assert method in paths[path]


@pytest.mark.parametrize("stage,method", [
    ("transcript", "post"), ("soap", "post"), ("icd", "post"), ("report", "get"),
])
def test_invalid_uuid_is_422_before_services(client, stage, method):
    response = getattr(client, method)(f"/api/v1/{stage}/not-a-uuid")
    assert response.status_code == 422
    assert any(error["loc"] == ["path", "audio_id"] for error in response.json()["detail"])


def test_upload_requires_multipart_file(client):
    response = client.post("/api/v1/audio/upload")
    assert response.status_code == 422
    assert any(error["loc"] == ["body", "file"] for error in response.json()["detail"])


def test_upload_uses_real_service_with_fake_persistence(client, v1, monkeypatch):
    def save(repository, record):
        record.id = uuid4()
        record.created_at = datetime.now(timezone.utc)
        return record

    monkeypatch.setattr(v1.upload.AudioRepository, "create", save)
    response = client.post("/api/v1/audio/upload", files={"file": ("synthetic.wav", b"fixture", "audio/wav")})
    assert response.status_code == 200
    result = response.json()
    assert result["file_size"] == 7
    assert result["status"] == "uploaded"
    assert "file_path" not in result


def test_soap_route_calls_mocked_ollama_and_validates_v1_response(client, v1, monkeypatch):
    history = "The patient reports chest pain."
    sections = {
        "subjective": "Chief Complaint: Reports chest pain.",
        "objective": "Blood pressure measured 118/76 mmHg.",
        "assessment": "The clinician is considering possible pulmonary embolism.",
        "plan": "The clinician plans to order imaging.",
    }
    transcript = SimpleNamespace(id=uuid4(), transcript=" ".join([
        history, sections["objective"], sections["assessment"], sections["plan"],
    ]))
    output = sections | {"subjective": [1]}
    monkeypatch.setattr(v1.soap.SOAPRepository, "get_transcript_by_audio", lambda self, _: transcript)
    monkeypatch.setattr(v1.soap, "chat", lambda **kwargs: SimpleNamespace(
        message=SimpleNamespace(content="```json\n" + json.dumps(output) + "\n```")))

    def save(repository, record):
        record.id = uuid4()
        record.created_at = datetime.now(timezone.utc)
        return record

    monkeypatch.setattr(v1.soap.SOAPRepository, "create", save)
    response = client.post(f"/api/v1/soap/{uuid4()}")
    assert response.status_code == 200
    assert response.json()["soap_json"] == sections
    assert response.json()["transcript_id"] == str(transcript.id)


@pytest.mark.parametrize("diagnosis", ["pulmonary embolism", "acute coronary syndrome"])
def test_soap_omits_unsupported_findings_and_preserves_uncertainty(v1, monkeypatch, diagnosis, local_icd_catalog):
    assessment = f"The clinician is considering possible {diagnosis}."
    planned_exam = "The clinician will examine the chest."
    documented_plan = "The clinician plans to arrange follow-up."
    transcript = SimpleNamespace(
        id=uuid4(), transcript=f"The patient reports chest pain. {assessment} "
        f"{planned_exam} {documented_plan}",
    )
    model_output = {
        "subjective": [1],
        "objective": (
            f"{planned_exam} Pulse 90 bpm. BP 140/90 mmHg. Temperature 98.6°F. "
            "SpO2 98%. Bilateral lung crackles. Left chest tenderness."
        ),
        "assessment": f"{diagnosis.capitalize()}. {assessment}",
        "plan": f"{documented_plan} Start an anticoagulant.",
    }
    service = v1.soap.SOAPService(None)
    monkeypatch.setattr(service.repository, "get_transcript_by_audio", lambda _: transcript)
    monkeypatch.setattr(service.repository, "create", lambda note: note)
    monkeypatch.setattr(v1.soap, "chat", lambda **kwargs: SimpleNamespace(
        message=SimpleNamespace(content=json.dumps(model_output)),
    ))

    note = service.generate(uuid4())

    assert note.soap_json == {
        "subjective": "Chief Complaint: Reports chest pain.",
        "objective": "Not documented in transcript",
        "assessment": assessment,
        "plan": documented_plan,
    }
    assert v1.icd.ICDRepository().search(note.soap_json["assessment"]) == []


@pytest.mark.parametrize("model_output", [
    "Here is the note, in prose.",
    '{"subjective": "Symptoms began recently.", "objective": "Pulse 90 bpm. Bilateral lung crackles.", '
    '"assessment": "Pulmonary embolism.", "plan": "Start anticoagulation."}',
])
def test_soap_fallback_recovers_clinician_evidence_without_history_dialogue(client, v1, monkeypatch, caplog, model_output, local_icd_catalog):
    from unittest.mock import Mock

    text = (
        "Have you had any chest discomfort? I've been having chest pain since yesterday\n"
        "Patient: No fever\n"
        "So at this point we would do a physical exam. "
        "Right now it sounds like it could be a pulmonary embolism. "
        "We will order imaging."
    )
    transcript = SimpleNamespace(id=uuid4(), transcript=text)
    monkeypatch.setattr(v1.soap.SOAPRepository, "get_transcript_by_audio",
                        lambda self, _: transcript)
    monkeypatch.setattr(v1.soap, "chat", lambda **kwargs: SimpleNamespace(
        message=SimpleNamespace(content=model_output),
    ))

    def persist(note):
        note.id = uuid4()
        note.created_at = datetime.now(timezone.utc)
        return note

    save = Mock(side_effect=persist)
    monkeypatch.setattr(v1.soap.SOAPRepository, "create", save)

    response = client.post(f"/api/v1/soap/{uuid4()}")

    assert response.status_code == 200
    assert response.json()["soap_json"] == {
        "subjective": "Not documented in transcript",
        "objective": "Not documented in transcript",
        "assessment": "Right now it sounds like it could be a pulmonary embolism.",
        "plan": "So at this point we would do a physical exam.\nWe will order imaging.",
    }
    save.assert_called_once()
    reason = "invalid model JSON" if not model_output.startswith("{") else "no grounded model excerpts"
    assert reason in caplog.text
    assert "chest pain" not in caplog.text
    assert "Bilateral lung crackles" not in caplog.text
    assert v1.icd.ICDRepository().search(response.json()["soap_json"]["assessment"]) == []


def test_soap_fallback_preserves_explicit_attribution(v1):
    text = (
        "Patient: I suspect this is a pulmonary embolism. We will order imaging.\n"
        "Patient: We should start a medication\n"
        "Clinician: On examination the abdomen is soft\n"
        "Clinician: We suspect a pulmonary embolism but cannot confirm it\n"
        "Clinician: I will arrange a follow-up"
    )
    assert v1.soap._extract_fallback(v1.soap._transcript_excerpts(text)) == {
        "objective": "Clinician: On examination the abdomen is soft",
        "assessment": "Clinician: We suspect a pulmonary embolism but cannot confirm it",
        "plan": "Clinician: I will arrange a follow-up",
    }


def test_soap_fallback_recovers_sections_from_fictional_unlabeled_transcript(v1):
    transcript = (
        "What brings you in today? I feel a sharp pain in my chest when I breathe in. "
        "Right now um it sounds like it could be a pulmonary embolism. "
        "So at this point we would do a physical exam."
    )

    sections = v1.soap._extract_fallback(v1.soap._transcript_excerpts(transcript))
    assert "subjective" not in sections
    assert "it could be" in sections["assessment"]
    assert "pulmonary embolism" in sections["assessment"]
    assert "would do a physical exam" in sections["plan"]
    assert "objective" not in sections
    for excerpts in sections.values():
        assert all(excerpt in transcript for excerpt in excerpts.splitlines())


def test_soap_fallback_excludes_patient_dialogue_and_preserves_qualified_impression(v1):
    transcript = (
        "Have you been coughing up blood? Um no I haven't. "
        "How long has this been going on? I I have had chest pain for a week. "
        "Right now um it sounds like it could be an embolism but we cannot confirm that. "
        "We would do a physical exam."
    )
    sections = v1.soap._extract_fallback(v1.soap._transcript_excerpts(transcript))

    assert "subjective" not in sections
    assert sections["assessment"] == (
        "Right now um it sounds like it could be an embolism but we cannot confirm that."
    )
    assert sections["plan"] == "We would do a physical exam."
    assert "objective" not in sections


@pytest.mark.parametrize("model_output", [
    "{}",
    "{malformed",
    '{"assessment": "acute coronary syndrome."}',
    '{"subjective": "Not documented in transcript", "objective": "Not documented in transcript", '
    '"assessment": "Not documented in transcript", "plan": "Not documented in transcript"}',
    '{"assessment": "synthetic-private-marker"',
])
def test_soap_rejects_unusable_generation_before_write(client, v1, monkeypatch, model_output):
    from unittest.mock import Mock

    transcript = SimpleNamespace(id=uuid4(), transcript="Possible acute coronary syndrome.")
    save = Mock(side_effect=AssertionError("Unusable SOAP must never be written."))
    monkeypatch.setattr(v1.soap.SOAPRepository, "get_transcript_by_audio", lambda self, _: transcript)
    monkeypatch.setattr(v1.soap.SOAPRepository, "create", save)
    monkeypatch.setattr(v1.soap, "chat", lambda **kwargs: SimpleNamespace(
        message=SimpleNamespace(content=model_output),
    ))
    response = client.post(f"/api/v1/soap/{uuid4()}")
    assert response.status_code == 502
    assert "synthetic-private-marker" not in response.text
    assert transcript.transcript not in response.text
    save.assert_not_called()


def test_soap_accepts_only_full_source_excerpts_with_surface_differences(v1):
    transcript = (
        "I've had nausea since yesterday. No blood in the stool.\n"
        "Temperature measured 37.2 °C. Blood pressure measured 118/76 mmHg. "
        "The abdomen is soft. We will examine the chest. "
        "\nAssessment:\nPossible gastroenteritis.\nI will arrange a follow-up."
    )
    response = {
        "subjective": "“I'VE HAD  NAUSEA SINCE YESTERDAY”\n'no blood in the stool'\nHad nausea",
        "objective": (
            "temperature measured 37.2 °C\nTemperature measured 38.2 °C. "
            "Blood pressure measured 118/76 kPa. Blood pressure measured 118/76 MMHG. The abdomen is soft. We will examine the chest."
        ),
        "assessment": "'possible gastroenteritis'",
        "plan": "i will arrange a follow-up\nStart an antibiotic.",
    }
    assert v1.soap._ground_sections(response, v1.soap._transcript_excerpts(transcript)) == {
        "subjective": "Not documented in transcript",
        "objective": "Temperature measured 37.2 °C.\nThe abdomen is soft.",
        "assessment": "Possible gastroenteritis.",
        "plan": "I will arrange a follow-up.",
    }


def test_soap_abstains_when_normalization_collides(v1):
    grounded = v1.soap._ground_sections(
        {"objective": "Blood pressure measured 118/76 mmHg"},
        v1.soap._transcript_excerpts(
            'Blood pressure measured 118/76 mmHg. "Blood pressure measured 118/76 mmHg?"'
        ),
    )
    assert grounded["objective"] == "Not documented in transcript"


def test_transcript_route_returns_stored_response_without_inference(client, v1, monkeypatch):
    from unittest.mock import Mock

    audio_id = uuid4()
    stored = SimpleNamespace(
        id=uuid4(), audio_id=audio_id, transcript="Stored synthetic speech.",
        language="en", created_at=datetime.now(timezone.utc),
    )
    get_stored = Mock(return_value=stored)
    get_audio = Mock(side_effect=AssertionError("Stored transcript must bypass audio lookup."))
    create = Mock(side_effect=AssertionError("Stored transcript must bypass INSERT."))
    repo = v1.whisper.TranscriptRepository
    monkeypatch.setattr(repo, "get_transcript", get_stored)
    monkeypatch.setattr(repo, "get_audio", get_audio)
    monkeypatch.setattr(repo, "create", create)

    response = client.post(f"/api/v1/transcript/{audio_id}")

    assert response.status_code == 200
    assert response.json() == {
        "id": str(stored.id), "audio_id": str(audio_id), "transcript": stored.transcript,
        "language": stored.language,
        "created_at": stored.created_at.isoformat().replace("+00:00", "Z"),
    }
    get_stored.assert_called_once_with(audio_id)
    get_audio.assert_not_called()
    create.assert_not_called()
    v1.model.transcribe.assert_not_called()


def test_transcript_route_runs_fake_whisper_without_downloads(client, v1, monkeypatch):
    audio_id = uuid4()
    path = v1.files.get_upload_path("fixture.wav")
    path.write_bytes(b"synthetic")
    monkeypatch.setattr(v1.whisper.TranscriptRepository, "get_transcript", lambda self, _: None)
    monkeypatch.setattr(v1.whisper.TranscriptRepository, "get_audio",
                        lambda self, _: SimpleNamespace(id=audio_id, file_path=str(path)))

    def save(repository, record):
        record.id = uuid4()
        record.created_at = datetime.now(timezone.utc)
        return record

    monkeypatch.setattr(v1.whisper.TranscriptRepository, "create", save)
    v1.model.transcribe.side_effect = None
    v1.model.transcribe.return_value = (iter([SimpleNamespace(text="Synthetic speech.")]),
                                       SimpleNamespace(language="en"))
    response = client.post(f"/api/v1/transcript/{audio_id}")
    assert response.status_code == 200
    assert response.json()["audio_id"] == str(audio_id)
    assert response.json()["transcript"] == "Synthetic speech."


def test_icd_route_uses_catalog_without_inference(client, v1, monkeypatch):
    import pandas as pd
    from app.core.icd_cache import ICDCache

    transcript = SimpleNamespace(soap_note=SimpleNamespace(soap_json={"assessment": "synthetic cough"}))
    monkeypatch.setattr(v1.icd.SOAPRepository, "get_transcript_by_audio", lambda self, _: transcript)
    monkeypatch.setattr(ICDCache, "get_dataframe", classmethod(lambda cls: pd.DataFrame([
        {"code": "DEMO1", "description": "synthetic cough"},
    ])))
    response = client.post(f"/api/v1/icd/{uuid4()}")
    assert response.status_code == 200
    assert response.json()["normalized_diagnoses"] == ["synthetic cough"]
    assert response.json()["recommendations"] == [
        {"code": "DEMO1", "description": "synthetic cough", "confidence": 100}]


@pytest.mark.parametrize(("assessment", "normalized", "expected_pairs"), [
    ("possible acute coronary syndrome", [], []),
    ("fictional chest pain", ["fictional chest pain"],
     ["RDEMO1 - Fictional chest pain, unspecified"]),
    ("Assessment.\nFictional cough.", ["fictional cough"], ["RDEMO3 - Fictional cough"]),
    ("Assessment:\r\nPossible fictional cough.", [], []),
    ("Assessment.\nNo fictional cough.", [], []),
    ("Assessment.\nFictional cough.\nFictional chest pain.", [], []),
])
def test_icd_api_streamlit_and_pdf_agree(
    client, v1, monkeypatch, assessment, normalized, expected_pairs, local_icd_catalog,
):
    from unittest.mock import Mock

    from app.utils import pdf_generator
    from frontend.components import icd as icd_component

    audio_id = uuid4()
    transcript = SimpleNamespace(
        transcript="Synthetic fixture only.",
        soap_note=SimpleNamespace(soap_json={"assessment": assessment}),
    )
    monkeypatch.setattr(v1.icd.SOAPRepository, "get_transcript_by_audio",
                        lambda self, _: transcript)
    monkeypatch.setattr(v1.report.ReportRepository, "get_report_data",
                        lambda self, _: {"transcript": transcript, "soap": transcript.soap_note})

    response = client.post(f"/api/v1/icd/{audio_id}")
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"assessment", "normalized_diagnoses", "recommendations"}
    assert payload["assessment"] == assessment
    assert payload["normalized_diagnoses"] == normalized
    assert [
        f"{item['code']} - {item['description']}" for item in payload["recommendations"]
    ] == expected_pairs

    streamlit = Mock()
    monkeypatch.setattr(icd_component, "st", streamlit)
    icd_component.render_icd(payload)
    label = "Unverified ICD-10 suggestions"
    empty_message = "No supported ICD-10 suggestion"
    streamlit.subheader.assert_called_once_with(label)
    assert [call.args[0] for call in streamlit.write.call_args_list] == expected_pairs
    if expected_pairs:
        streamlit.info.assert_not_called()
    else:
        streamlit.info.assert_called_once_with(empty_message)

    paragraphs = []
    original_paragraph = pdf_generator.Paragraph

    def record_paragraph(text, style):
        paragraphs.append(text)
        return original_paragraph(text, style)

    monkeypatch.setattr(pdf_generator, "Paragraph", record_paragraph)
    report = client.get(f"/api/v1/report/{audio_id}")
    assert report.status_code == 200
    assert report.content.startswith(b"%PDF-")
    assert report.content.rstrip().endswith(b"%%EOF")
    heading = paragraphs.index(f"<b>{label}</b>")
    assert paragraphs[heading + 1:] == (expected_pairs or [empty_message])


def test_report_route_renders_pdf_without_inference(client, v1, monkeypatch):
    import re

    import pandas as pd
    from reportlab import rl_config
    from app.core.icd_cache import ICDCache

    monkeypatch.setattr(rl_config, "pageCompression", 0)
    monkeypatch.setattr(ICDCache, "get_dataframe", classmethod(lambda cls: pd.DataFrame([
        {"code": "DEMO1", "description": "synthetic cough"},
    ])))
    monkeypatch.setattr(v1.report.ReportRepository, "get_report_data", lambda self, _: {
        "transcript": SimpleNamespace(transcript="Synthetic <b>literal</b> & text."),
        "soap": SimpleNamespace(soap_json={key: "synthetic cough"
                     for key in ("subjective", "objective", "assessment", "plan")}),
    })
    audio_id = uuid4()
    response = client.get(f"/api/v1/report/{audio_id}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/pdf")
    assert response.content.startswith(b"%PDF-")
    assert response.content.rstrip().endswith(b"%%EOF")
    assert f"Audio identifier: {audio_id}".encode() in response.content
    assert b"/Subject (Original AI-generated draft)" in response.content
    rendered_text = b"".join(re.findall(rb"\(([^()]*)\) Tj", response.content))
    assert b"Synthetic <b>literal</b> & text." in rendered_text


@pytest.mark.parametrize("filename,mime,limit", [
    ("unsupported.txt", "text/plain", 100), ("fixture.wav", "audio/wav", 0),
])
def test_v1_upload_service_errors_currently_surface_as_500(v1, filename, mime, limit, monkeypatch):
    """Characterization of a documented V1 defect, not the desired V2 contract."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(v1.config.settings, "MAX_AUDIO_SIZE_MB", limit)
    with TestClient(v1.app, raise_server_exceptions=False) as client:
        response = client.post("/api/v1/audio/upload", files={"file": (filename, b"synthetic", mime)})
    assert response.status_code == 500


@pytest.mark.parametrize("segments", [
    [],
    [{"start": 2.5, "end": 3.5, "text": " late\n "},
     {"start": 0, "end": 1, "text": " early "}],
    [{"start": 0, "end": 0, "text": " legacy zero duration "}],
    [{"text": " legacy text-only "}],
    [{"start": 0, "end": 1, "text": ""}, {"start": 1, "end": 2, "text": " \t"}],
])
def test_v1_transcript_contract_is_unchanged_with_timestamp_foundation(client, v1, monkeypatch, segments):
    audio_id = uuid4()
    path = v1.files.get_upload_path("synthetic.wav")
    path.write_bytes(b"synthetic fixture")
    monkeypatch.setattr(v1.whisper.TranscriptRepository, "get_transcript", lambda self, _: None)
    monkeypatch.setattr(v1.whisper.TranscriptRepository, "get_audio",
                        lambda self, _: SimpleNamespace(id=audio_id, file_path=str(path)))

    def save(repository, record):
        record.id = uuid4()
        record.created_at = datetime.now(timezone.utc)
        return record

    monkeypatch.setattr(v1.whisper.TranscriptRepository, "create", save)
    v1.model.transcribe.side_effect = None
    v1.model.transcribe.return_value = (
        iter(SimpleNamespace(**segment) for segment in segments), SimpleNamespace(language="fr"))
    response = client.post(f"/api/v1/transcript/{audio_id}")
    assert response.status_code == 200
    expected_fields = {"id", "audio_id", "transcript", "language", "created_at"}
    assert set(response.json()) == expected_fields
    assert response.json()["transcript"] == " ".join(segment["text"].strip() for segment in segments)
    assert response.json()["audio_id"] == str(audio_id)
    assert response.json()["language"] == "fr"
    components = client.get("/openapi.json").json()["components"]["schemas"]
    assert set(components["TranscriptResponse"]["properties"]) == expected_fields
    assert "TranscriptSegment" not in components
    assert "TimestampedTranscript" not in components
    v1.model.transcribe.assert_called_once_with(str(path))


@pytest.mark.parametrize(("method", "route"), [("post", "icd"), ("get", "report")])
def test_catalog_dependent_routes_report_missing_local_data(client, monkeypatch, tmp_path, method, route):
    from app.core import icd_cache

    monkeypatch.setattr(icd_cache, "CATALOG_PATH", tmp_path / "absent-private-catalog.csv")
    response = getattr(client, method)(f"/api/v1/{route}/{uuid4()}")
    assert response.status_code == 503
    assert response.json() == {
        "detail": "The local ICD-10-CM catalog is unavailable. See the development setup guide.",
    }


def test_review_lookup_never_overwrites_or_falls_back_to_stored_assessment(
    client, v1, monkeypatch, local_icd_catalog,
):
    stored = {"assessment": "My assessment is fictional cough."}
    transcript = SimpleNamespace(soap_note=SimpleNamespace(soap_json=stored))
    monkeypatch.setattr(v1.icd.SOAPRepository, "get_transcript_by_audio", lambda *_: transcript)
    url = f"/api/v1/icd/{uuid4()}"
    for text, codes in [
        ("My assessment is fictional chest pain.", ["RDEMO1"]),
        ("Possible fictional chest pain.", []), ("", []),
    ]:
        result = client.post(url, json={"assessment": text}).json()
        assert result["assessment"] == text
        assert [row["code"] for row in result["recommendations"]] == codes
    assert client.post(url, json={"assessment": None}).status_code == 422
    assert client.post(url, json={"assessment": "a" * 10001}).status_code == 422
    assert stored == {"assessment": "My assessment is fictional cough."}
    assert client.post(url).json()["recommendations"][0]["code"] == "RDEMO3"
