from fastapi import APIRouter
from pydantic import BaseModel

from app.api.deps import SettingsDep

router = APIRouter(tags=["system"])


class HealthResponse(BaseModel):
    status: str
    application: str
    version: str


@router.get("/health", response_model=HealthResponse, summary="Liveness check")
async def health(settings: SettingsDep) -> HealthResponse:
    """Report that the API process is running. Does not touch external services."""
    return HealthResponse(status="healthy", application=settings.APP_NAME, version=settings.APP_VERSION)
