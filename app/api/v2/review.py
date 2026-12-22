"""V2 consultation review routes with safe errors and caller-owned transactions."""
import re
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.domain.revisions import IdempotencyConflict, VersionConflict
from app.repositories.review_repository import SQLReviewRepository
from app.schemas.review import (
    FinalizedDocument, FinalizeReview, ICDConfirmation, ReviewMeta, ReviewResponse, ReviewResult,
    ReviewState, SavedICD, SavedSOAP, SOAPEdit,
)
from app.services.review import ConsultationReview, ReviewError, VerifiedIdentity


def verified_identity(request):
    identity = request.scope.get("acs.verified_identity")
    if (not isinstance(identity, VerifiedIdentity)
            or not isinstance(identity.issuer, str) or not identity.issuer.strip()
            or not isinstance(identity.subject, str) or not identity.subject.strip()):
        raise ReviewError(401, "UNAUTHENTICATED", "Sign in to access consultation reviews.")
    return identity


class ReviewRoute(APIRoute):
    def get_route_handler(self):
        route = super().get_route_handler()

        async def handle(request):
            request.state.review_request_id = uuid4()
            try:
                request.state.review_identity = verified_identity(request)
                return await route(request)
            except ReviewError as error:
                status, code, message = error.status, error.code, error.message
            except VersionConflict:
                status, code, message = 412, "VERSION_CONFLICT", "Reload the consultation before saving."
            except IdempotencyConflict:
                status, code, message = 422, "IDEMPOTENCY_KEY_REUSED", "This request key was already used."
            except RequestValidationError:
                status, code, message = 422, "INVALID_INPUT", "Check the review request fields."
            except (ResponseValidationError, ValidationError):
                status, code, message = 500, "INVALID_STORED_REVIEW", "The stored review could not be displayed."
            except SQLAlchemyError:
                status, code, message = 503, "REVIEW_UNAVAILABLE", "Review storage is temporarily unavailable."
            headers = {"Cache-Control": "no-store"}
            if status == 401:
                headers["WWW-Authenticate"] = "Bearer"
            return JSONResponse(
                status_code=status, headers=headers,
                content={"error": {"code": code, "message": message, "fields": [],
                                   "current_version": None, "run_id": None},
                         "meta": {"request_id": str(request.state.review_request_id)}},
            )

        return handle


def review_session():
    from app.database.session import SessionLocal

    with SessionLocal() as session:
        yield session


router = APIRouter(prefix="/consultations/{cid}", tags=["V2 consultation review"], route_class=ReviewRoute)
Database = Annotated[Session, Depends(review_session)]


def respond(request, response, data, *, version=None, replayed=False):
    response.headers["Cache-Control"] = "no-store"
    if version is not None:
        response.headers["ETag"] = f'"{version}"'
    return {"data": data, "meta": ReviewMeta(request_id=request.state.review_request_id, replayed=replayed)}


@router.get("/review", response_model=ReviewResponse[ReviewState])
def get_review(cid: UUID, request: Request, response: Response, db: Database):
    with db.begin():
        state = ConsultationReview(SQLReviewRepository(db), cid, request.state.review_identity).state()
    return respond(request, response, state, version=state.version)


@router.get("/soap-revisions/{revision_id}", response_model=ReviewResponse[SavedSOAP])
def get_soap(cid: UUID, revision_id: UUID, request: Request, response: Response, db: Database):
    with db.begin():
        data = ConsultationReview(SQLReviewRepository(db), cid, request.state.review_identity).saved_soap(revision_id)
    return respond(request, response, data)


@router.get("/icd-revisions/{revision_id}", response_model=ReviewResponse[SavedICD])
def get_icd(cid: UUID, revision_id: UUID, request: Request, response: Response, db: Database):
    with db.begin():
        data = ConsultationReview(SQLReviewRepository(db), cid, request.state.review_identity).saved_icd(revision_id)
    return respond(request, response, data)


def command_headers(
    if_match: Annotated[str | None, Header()] = None,
    idempotency_key: Annotated[str | None, Header()] = None,
):
    if if_match is None:
        raise ReviewError(428, "PRECONDITION_REQUIRED", "Provide the current consultation version.")
    if not re.fullmatch(r'"[1-9][0-9]{0,18}"', if_match) or int(if_match[1:-1]) > 2**63 - 1:
        raise ReviewError(400, "INVALID_VERSION", "Provide a quoted consultation version.")
    if not idempotency_key or not idempotency_key.strip() or not re.fullmatch(r"[ -~]{1,128}", idempotency_key):
        raise ReviewError(422, "INVALID_IDEMPOTENCY_KEY", "Provide a valid idempotency key.")
    return int(if_match[1:-1]), idempotency_key


CommandHeaders = Annotated[tuple[int, str], Depends(command_headers)]


def run_command(cid, request, response, db, headers, operation, body):
    with db.begin():
        service = ConsultationReview(SQLReviewRepository(db), cid, request.state.review_identity, write=True)
        revision_id, version, status, replayed = service.mutate(
            operation, body, *headers, request.state.review_request_id)
    response.status_code = status
    return respond(request, response, ReviewResult(revision_id=revision_id), version=version, replayed=replayed)


@router.post("/soap-revisions", response_model=ReviewResponse[ReviewResult], status_code=201)
def save_soap(cid: UUID, body: SOAPEdit, request: Request, response: Response, db: Database,
              headers: CommandHeaders):
    return run_command(cid, request, response, db, headers, "soap-revisions", body)


@router.post("/icd-confirmations", response_model=ReviewResponse[ReviewResult], status_code=201)
def confirm_icd(cid: UUID, body: ICDConfirmation, request: Request, response: Response, db: Database,
                headers: CommandHeaders):
    return run_command(cid, request, response, db, headers, "icd-confirmations", body)


@router.post("/review-finalizations", response_model=ReviewResponse[ReviewResult], status_code=201)
def finalize(cid: UUID, body: FinalizeReview, request: Request, response: Response, db: Database,
             headers: CommandHeaders):
    return run_command(cid, request, response, db, headers, "review-finalizations", body)


@router.get("/review-finalizations/{revision_id}", response_model=ReviewResponse[FinalizedDocument])
def finalized_document(cid: UUID, revision_id: UUID, request: Request, response: Response, db: Database):
    with db.begin():
        data = ConsultationReview(SQLReviewRepository(db), cid, request.state.review_identity).finalized_document(revision_id)
    return respond(request, response, data)


@router.get("/review-finalizations/{revision_id}/pdf", response_class=Response,
            responses={200: {"content": {"application/pdf": {}}}})
def finalized_pdf(cid: UUID, revision_id: UUID, request: Request, db: Database):
    with db.begin():
        pdf = ConsultationReview(SQLReviewRepository(db), cid, request.state.review_identity).finalized_pdf(revision_id)
    return Response(pdf, media_type="application/pdf", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="review-{revision_id}.pdf"',
        "X-Content-Type-Options": "nosniff",
    })
