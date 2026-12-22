from fastapi import APIRouter

from app.api.v1.router import router as v1_router
from app.api.v2.review import router as review_router

api_router = APIRouter()

api_router.include_router(
    v1_router,
    prefix="/api/v1",
)
api_router.include_router(review_router, prefix="/api/v2")
