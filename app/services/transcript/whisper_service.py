from pathlib import Path
from uuid import UUID

from faster_whisper import WhisperModel
from sqlalchemy.orm import Session

from app.database.models.audio import Audio
from app.database.models.transcript import Transcript
from app.repositories.transcript_repository import TranscriptRepository
from app.schemas.transcript_segments import TimestampedTranscript
from app.services.transcript.segment_normalization import normalize_transcription

from app.core.whisper import model

class WhisperService:
    """
    Handles speech-to-text using Faster Whisper.
    """

    def __init__(self, db: Session):
        self.repository = TranscriptRepository(db)

        # Load the model once

    def transcribe(self, audio_id: UUID) -> Transcript:
        existing = self.repository.get_transcript(audio_id)
        if existing is not None:
            return existing

        audio = self._get_audio(audio_id)

        segments, info = model.transcribe(audio.file_path)

        transcript_text = " ".join(
            segment.text.strip()
            for segment in segments
        )

        transcript = Transcript(
            audio_id=audio.id,
            transcript=transcript_text,
            language=info.language,
        )

        return self.repository.create(transcript)

    def transcribe_segments(self, audio_id: UUID) -> TimestampedTranscript:
        """Infer and normalize timed ASR in memory; never persist or approve it.

        This is an alternative internal entry point, not an extra inference step
        after the V1 endpoint. The V1 path intentionally retains its text-only
        handling, including provider outputs without usable timestamps.
        """
        audio = self._get_audio(audio_id)
        segments, info = model.transcribe(audio.file_path)
        return normalize_transcription(segments, language=info.language)

    def _get_audio(self, audio_id: UUID) -> Audio:
        audio = self.repository.get_audio(audio_id)
        if audio is None:
            raise ValueError("Audio not found.")
        if not Path(audio.file_path).exists():
            raise FileNotFoundError("Audio file not found.")
        return audio
