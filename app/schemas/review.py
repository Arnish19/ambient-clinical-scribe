"""Request and response contracts for the persistent review workflow."""
import unicodedata
from datetime import datetime
from typing import Annotated, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.soap_evidence import EvidenceView


class ReviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


SOAP_SECTION_LIMIT = 50000


class SOAPText(ReviewModel):
    subjective: str = Field(max_length=SOAP_SECTION_LIMIT)
    objective: str = Field(max_length=SOAP_SECTION_LIMIT)
    assessment: str = Field(max_length=SOAP_SECTION_LIMIT)
    plan: str = Field(max_length=SOAP_SECTION_LIMIT)

    @field_validator("*")
    @classmethod
    def valid_text(cls, value: str) -> str:
        if any(unicodedata.category(char) in {"Cc", "Cs"} and char not in "\n\r\t" for char in value):
            raise ValueError("Unsupported control character.")
        return value


class SOAPEdit(ReviewModel):
    base_revision_id: UUID
    generated_revision_id: UUID
    soap: SOAPText
    edit_reason: str = Field(min_length=1, max_length=1000)

    @field_validator("edit_reason")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip() or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value):
            raise ValueError("Provide a valid edit reason.")
        return value


ICDCode = Annotated[str, Field(pattern=r"^[A-Z][0-9A-Z.]{1,15}$")]


class ICDConfirmation(ReviewModel):
    soap_revision_id: UUID
    suggestion_revision_id: UUID
    selected_codes: list[ICDCode] = Field(max_length=200)

    @field_validator("selected_codes")
    @classmethod
    def unique_codes(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("Select each suggested code at most once.")
        return sorted(value)


class FinalizeReview(ReviewModel):
    soap_revision_id: UUID
    icd_revision_id: UUID
    attestation: Literal[True]

    @field_validator("attestation", mode="before")
    @classmethod
    def explicit_true(cls, value):
        if value is not True:
            raise ValueError("Explicit confirmation is required.")
        return value


class Suggestion(ReviewModel):
    code: ICDCode
    description: str


class ReviewState(ReviewModel):
    consultation_id: UUID
    mode: Literal["clinical", "demo"]
    version: int
    generated_revision_id: UUID
    generated_soap: SOAPText
    generated_evidence: EvidenceView | None = None
    soap_revision_id: UUID
    edited_soap: SOAPText | None
    suggestion_revision_id: UUID | None
    suggestions: list[Suggestion]
    icd_revision_id: UUID | None
    selected_codes: list[ICDCode]
    finalized_revision_id: UUID | None
    status: Literal["generated", "draft", "confirmed", "finalized"]
    can_edit: bool
    can_confirm: bool
    can_finalize: bool


class SavedSOAP(ReviewModel):
    revision_id: UUID
    parent_revision_id: UUID | None
    source_transcript_id: UUID
    generated_revision_id: UUID
    soap: SOAPText


class SavedICD(ReviewModel):
    revision_id: UUID
    source_soap_id: UUID
    suggestion_revision_id: UUID
    suggestions: list[Suggestion]
    selected_codes: list[ICDCode]
    confirmed: bool


class FinalizedDocument(ReviewModel):
    revision_id: UUID
    consultation_id: UUID
    mode: Literal["clinical", "demo"]
    soap_revision_id: UUID
    icd_revision_id: UUID
    soap: SOAPText
    selected_icd: list[Suggestion]
    finalized_at: datetime
    current: bool


class ReviewResult(ReviewModel):
    revision_id: UUID


class ReviewMeta(ReviewModel):
    request_id: UUID
    replayed: bool = False


Data = TypeVar("Data")


class ReviewResponse(ReviewModel, Generic[Data]):
    data: Data
    meta: ReviewMeta
