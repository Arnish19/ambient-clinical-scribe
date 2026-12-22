from types import SimpleNamespace
from uuid import uuid4

import pandas as pd
import pytest


def test_icd_matching_sorts_filters_and_limits_synthetic_reference_data(v1, monkeypatch):
    from app.core.icd_cache import ICDCache
    from app.repositories.icd_repository import ICDRepository

    dataframe = pd.DataFrame([
        {"code": "DEMO1", "description": "synthetic cough"},
        {"code": "DEMO2", "description": "cough"},
        {"code": "DEMO3", "description": "zzzzzzzz"},
    ])
    monkeypatch.setattr(ICDCache, "get_dataframe", classmethod(lambda cls: dataframe))
    result = ICDRepository().search("  COUGH  ", limit=1)
    assert len(result) == 1
    assert result[0]["code"] == "DEMO2"
    assert result[0]["confidence"] == 100
    assert ICDRepository().search("qqqqqqqq") == []


@pytest.mark.parametrize(("assessment", "codes"), [
    ("acute coronary syndrome", []),
    ("possible acute coronary syndrome", []),
    ("suspected acute coronary syndrome", []),
    ("chest pain, possible acute coronary syndrome", []),
    ("  FICTIONAL   CHEST   PAIN  ", ["RDEMO1"]),
    ("fictional chest pain, unspecified", ["RDEMO1"]),
    ("fictional chest pain on breathing", ["RDEMO2"]),
    ("fictional cough", ["RDEMO3"]),
    ("", []),
    ("unknown synthetic phrase", []),
    ("fictional named syndrome", ["EDEMO1"]),
])
def test_conservative_matching_against_local_fictional_catalog(assessment, codes, local_icd_catalog):
    from app.repositories.icd_repository import ICDRepository

    assert [item["code"] for item in ICDRepository().search(assessment)] == codes


def test_ambiguous_catalog_titles_abstain(monkeypatch):
    from app.core.icd_cache import ICDCache
    from app.repositories.icd_repository import ICDRepository

    rows = pd.DataFrame([
        {"code": "R01", "description": "Synthetic symptom, unspecified"},
        {"code": "R02", "description": "Synthetic symptom, unspecified"},
    ])
    monkeypatch.setattr(ICDCache, "get_dataframe", classmethod(lambda cls: rows))
    repository = ICDRepository()
    assert repository.search("synthetic symptom") == []
    assert repository.search("synthetic symptom, unspecified") == []



def test_transcription_materializes_and_joins_segments_with_fake_whisper(v1):
    audio = SimpleNamespace(id=uuid4(), file_path=str(v1.files.get_upload_path("synthetic.wav")))
    from pathlib import Path

    Path(audio.file_path).write_bytes(b"synthetic fixture, not playable audio")
    service = v1.whisper.WhisperService(None)
    service.repository.get_transcript = lambda _: None
    service.repository.get_audio = lambda _: audio
    service.repository.create = lambda record: record
    v1.model.transcribe.return_value = (
        iter([SimpleNamespace(text=" First synthetic segment. "),
              SimpleNamespace(text=" Second synthetic segment. ")]),
        SimpleNamespace(language="en"),
    )
    v1.model.transcribe.side_effect = None
    record = service.transcribe(audio.id)
    assert record.audio_id == audio.id
    assert record.language == "en"
    assert record.transcript == "First synthetic segment. Second synthetic segment."


def test_pdf_generator_returns_complete_pdf_for_synthetic_report(v1):
    from app.utils.pdf_generator import PDFGenerator

    report = {"transcript": "Synthetic demonstration only.",
              "soap": {key: "Not documented in synthetic fixture."
                       for key in ("subjective", "objective", "assessment", "plan")},
              "icd": [{"code": "DEMO", "description": "Synthetic code, not for use"}]}
    pdf = PDFGenerator.generate(report)
    assert pdf.startswith(b"%PDF-")
    assert pdf.rstrip().endswith(b"%%EOF")
    assert len(pdf) > 500


@pytest.mark.parametrize(("assessment", "expected"), [
    ("Headache.", ["R51"]),
    ("My assessment is headache.", ["R51"]),
    ("  MY   ASSESSMENT is  Headache. ", ["R51"]),
    ("Assessment:\nMy assessment is cough.", ["R05"]),
    ("My assessment is no headache.", []),
    ("My assessment is not headache.", []),
    ("My assessment is possible headache.", []),
    ("My assessment is headache?", []),
    ("My assessment is headache. No cough.", []),
    ("My assessment is headache and cough.", []),
    ("My assessment is headache, resolved.", []),
    ("My assessment is headache with aura.", []),
    ("Patient: My assessment is headache.", []),
    ("I have a headache.", []),
    ("I suspect headache.", []),
    ("My assessment is panic.", []),
    ("Not documented in transcript", []),
])
def test_only_explicit_whole_assessment_matches(monkeypatch, assessment, expected):
    from app.core.icd_cache import ICDCache
    from app.repositories.icd_repository import ICDRepository

    rows = pd.DataFrame([
        {"code": "R51", "description": "Headache"},
        {"code": "R05", "description": "Cough"},
    ])
    monkeypatch.setattr(ICDCache, "get_dataframe", classmethod(lambda cls: rows))
    assert [row["code"] for row in ICDRepository().search(assessment)] == expected
