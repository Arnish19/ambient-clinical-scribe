from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.database


def make_audio(v1):
    path = v1.files.get_upload_path(f"{uuid4()}.wav")
    path.write_bytes(b"synthetic")
    return v1.models.Audio(original_filename="synthetic.wav", stored_filename=path.name,
                           file_path=str(path), file_size=9, content_type="audio/wav")


def test_relationships_jsonb_defaults_and_repository_commits(v1, postgres_session):
    from app.repositories.audio_repository import AudioRepository
    from app.repositories.report_repository import ReportRepository
    from app.repositories.soap_repository import SOAPRepository
    from app.repositories.transcript_repository import TranscriptRepository

    db = postgres_session
    audio = AudioRepository(db).create(make_audio(v1))
    transcript = TranscriptRepository(db).create(v1.models.Transcript(
        audio_id=audio.id, transcript="Synthetic fixture only.", language="en"))
    soap = SOAPRepository(db).create(v1.models.SOAPNote(
        transcript_id=transcript.id, soap_json={"assessment": "Synthetic fixture only."}))
    db.expire_all()
    loaded = db.get(v1.models.Audio, audio.id)
    assert loaded.transcript.id == transcript.id
    assert loaded.transcript.soap_note.id == soap.id
    assert loaded.transcript.soap_note.transcript.audio.id == audio.id
    assert loaded.status.value == "uploaded"
    assert loaded.created_at.tzinfo is not None
    assert loaded.transcript.soap_note.soap_json["assessment"] == "Synthetic fixture only."
    assert ReportRepository(db).get_report_data(audio.id)["soap"].id == soap.id


@pytest.mark.parametrize("constraint", ["stored_filename", "audio_transcript", "transcript_soap", "transcript_fk", "soap_fk", "required_text"])
def test_important_unique_foreign_key_and_not_null_constraints(v1, postgres_session, constraint):
    db = postgres_session
    audio = make_audio(v1)
    db.add(audio)
    db.flush()
    transcript = v1.models.Transcript(audio_id=audio.id, transcript="Synthetic", language="en")
    db.add(transcript)
    db.flush()
    db.add(v1.models.SOAPNote(transcript_id=transcript.id, soap_json={"assessment": "Synthetic"}))
    db.flush()
    if constraint == "stored_filename":
        duplicate = make_audio(v1)
        duplicate.stored_filename = audio.stored_filename
    elif constraint == "audio_transcript":
        duplicate = v1.models.Transcript(audio_id=audio.id, transcript="Duplicate")
    elif constraint == "transcript_soap":
        duplicate = v1.models.SOAPNote(transcript_id=transcript.id, soap_json={})
    elif constraint == "transcript_fk":
        duplicate = v1.models.Transcript(audio_id=uuid4(), transcript="Orphan")
    elif constraint == "soap_fk":
        duplicate = v1.models.SOAPNote(transcript_id=uuid4(), soap_json={})
    else:
        duplicate = make_audio(v1)
        duplicate.original_filename = None
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(duplicate)
            db.flush()
