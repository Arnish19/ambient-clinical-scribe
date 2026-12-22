from pydantic import BaseModel, Field


class ICDRecommendation(BaseModel):
    code: str
    description: str
    confidence: int = Field(description="Text similarity to the catalog description or a supported alias (0–100).")


class ICDResponse(BaseModel):
    assessment: str
    normalized_diagnoses: list[str]
    recommendations: list[ICDRecommendation]