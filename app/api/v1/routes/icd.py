from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.schemas.icd import ICDResponse
from app.services.icd.icd_service import ICDService

router = APIRouter(
    prefix="/icd",
    tags=["ICD-10"],
)


class AssessmentReview(BaseModel):
    """One session lookup. Never updates the stored SOAP note."""

    model_config = ConfigDict(extra="forbid")
    assessment: str = Field(max_length=10000)


@router.post(
    "/{audio_id}",
    response_model=ICDResponse,
)
def recommend_icd(
    audio_id: UUID,
    review: AssessmentReview | None = None,
    db: Session = Depends(get_db),
):

    service = ICDService(db)

    return service.recommend(audio_id, assessment=review.assessment if review else None)
