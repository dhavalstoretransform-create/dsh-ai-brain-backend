"""Liveness and readiness.

* ``GET /health``            liveness: the process is up. Never touches dependencies,
                             so a database outage does not make the orchestrator restart the API.
* ``GET /health/readiness``  readiness: PostgreSQL and Qdrant answer. 503 if any is down,
                             so a load balancer stops routing traffic here until they recover.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from app.api.deps import SettingsDep
from app.database.session import Database, get_database
from app.integrations.qdrant.client import QdrantConnection, get_qdrant

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/health", tags=["system"])


class HealthResponse(BaseModel):
    status: str
    application: str
    version: str


class DependencyCheck(BaseModel):
    status: Literal["up", "down"]
    latency_ms: float | None = None
    # Generic category only; real error details stay in server logs.
    error: Literal["timeout", "unavailable"] | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, DependencyCheck]


@router.get("", response_model=HealthResponse, summary="Liveness check")
async def health(settings: SettingsDep) -> HealthResponse:
    """Report that the API process is running. Does not touch external services."""
    return HealthResponse(status="healthy", application=settings.APP_NAME, version=settings.APP_VERSION)


async def _probe(name: str, check: Callable[[], Awaitable[None]], deadline: float) -> DependencyCheck:
    started = time.perf_counter()
    try:
        async with asyncio.timeout(deadline):
            await check()
    except TimeoutError:
        logger.warning("Readiness check failed: %s timed out", name)
        return DependencyCheck(status="down", error="timeout")
    except Exception as exc:  # any failure means "down"; details go to logs only
        logger.warning("Readiness check failed: %s (%s)", name, type(exc).__name__)
        logger.debug("Readiness check failure details for %s", name, exc_info=exc)
        return DependencyCheck(status="down", error="unavailable")
    return DependencyCheck(status="up", latency_ms=round((time.perf_counter() - started) * 1000, 1))


async def check_dependencies(
    database: Database, qdrant: QdrantConnection, deadline_seconds: float
) -> ReadinessResponse:
    postgres, vector_store = await asyncio.gather(
        _probe("postgres", database.ping, deadline_seconds),
        _probe("qdrant", qdrant.ping, deadline_seconds),
    )
    checks = {"postgres": postgres, "qdrant": vector_store}
    ready = all(check.status == "up" for check in checks.values())
    return ReadinessResponse(status="ready" if ready else "not_ready", checks=checks)


@router.get(
    "/readiness",
    response_model=ReadinessResponse,
    summary="Readiness check (PostgreSQL and Qdrant)",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def readiness(
    response: Response,
    settings: SettingsDep,
    database: Annotated[Database, Depends(get_database)],
    qdrant: Annotated[QdrantConnection, Depends(get_qdrant)],
) -> ReadinessResponse:
    result = await check_dependencies(database, qdrant, settings.READINESS_CHECK_TIMEOUT_SECONDS)
    response.headers["Cache-Control"] = "no-store"
    if result.status != "ready":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return result
