from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.models.audio import Audio
from app.database.models.transcript import Transcript


class TranscriptRepository:
    """
    Repository for transcript database operations.
    """

    def __init__(self, db: Session):
        self.db = db

    def get_audio(self, audio_id: UUID) -> Audio | None:
        return (
            self.db.query(Audio)
            .filter(Audio.id == audio_id)
            .first()
        )

    def get_transcript(self, audio_id: UUID) -> Transcript | None:
        return (
            self.db.query(Transcript)
            .filter(Transcript.audio_id == audio_id)
            .one_or_none()
        )

    def create(self, transcript: Transcript) -> Transcript:
        audio_id = transcript.audio_id
        self.db.add(transcript)
        try:
            self.db.commit()
        except IntegrityError as exc:
            diagnostics = getattr(exc.orig, "diag", None)
            if (
                getattr(exc.orig, "pgcode", None) != "23505"
                or getattr(diagnostics, "schema_name", None) != "public"
                or getattr(diagnostics, "table_name", None) != "transcripts"
                or getattr(diagnostics, "constraint_name", None) != "transcripts_audio_id_key"
            ):
                raise

            self.db.rollback()
            with Session(bind=self.db.get_bind()) as clean_db:
                existing = TranscriptRepository(clean_db).get_transcript(audio_id)
            if existing is None:
                raise
            return existing

        self.db.refresh(transcript)

        return transcript