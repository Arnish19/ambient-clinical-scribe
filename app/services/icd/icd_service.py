from uuid import UUID

from sqlalchemy.orm import Session

from app.repositories.icd_repository import ICDRepository, normalize_assessment
from app.repositories.soap_repository import SOAPRepository


class ICDService:
    """
    Looks up unverified ICD-10 suggestions from the SOAP assessment.
    """

    def __init__(self, db: Session):
        self.soap_repository = SOAPRepository(db)
        self.icd_repository = ICDRepository()

    def recommend(self, audio_id: UUID, *, assessment: str | None = None):

        transcript = self.soap_repository.get_transcript_by_audio(audio_id)

        if transcript is None:
            raise ValueError("Transcript not found.")

        if transcript.soap_note is None:
            raise ValueError("SOAP note not found.")

        if assessment is None:
            assessment = transcript.soap_note.soap_json.get("assessment", "")

        if not isinstance(assessment, str):
            assessment = ""

        recommendations = self.icd_repository.search(assessment)

        return {
            "assessment": assessment,
            "normalized_diagnoses": (
                [normalize_assessment(assessment)] if recommendations else []
            ),
            "recommendations": recommendations,
        }
