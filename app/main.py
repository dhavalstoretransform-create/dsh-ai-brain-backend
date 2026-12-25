"""Application factory and ASGI entry point (``uvicorn app.main:app``)."""

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.csrf import CSRF_HEADER
from app.api.v1.endpoints.health import check_dependencies
from app.api.v1.router import api_router
from app.core.config import Environment, Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import REQUEST_ID_HEADER, BodySizeLimitMiddleware, register_middleware
from app.database.errors import register_database_exception_handlers
from app.database.session import Database
from app.integrations.qdrant.client import QdrantConnection
from app.integrations.query_embedding import QueryEmbeddingClient

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    logger.info("Starting %s %s (%s)", settings.APP_NAME, settings.APP_VERSION, settings.APP_ENV.value)

    database = Database(settings)
    qdrant = QdrantConnection(settings)
    app.state.database = database
    app.state.qdrant = qdrant
    # Stage 3.8.3: the query embedding service client (no model here; nothing is contacted yet).
    query_embedding = QueryEmbeddingClient.from_settings(settings)
    app.state.query_embedding = query_embedding

    # Non-fatal: the API starts even if a dependency is down; /health/readiness reports it.
    report = await check_dependencies(database, qdrant, settings.READINESS_CHECK_TIMEOUT_SECONDS)
    for name, check in report.checks.items():
        log = logger.info if check.status == "up" else logger.warning
        log("Startup check: %s is %s", name, check.status)

    try:
        yield
    finally:
        closers = [("qdrant", qdrant.close), ("postgres", database.dispose)]
        if query_embedding is not None:
            closers.append(("query_embedding", query_embedding.close))
        for name, close in closers:
            try:
                await close()
            except Exception as exc:  # noqa: BLE001 - shutdown must continue for the other resource
                logger.warning("Error while closing %s: %s", name, type(exc).__name__)
        logger.info("Shutdown complete")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(
        settings.LOG_LEVEL,
        json_output=settings.APP_ENV is not Environment.DEVELOPMENT,
        secrets=settings.sensitive_values(),
    )

    docs_enabled = not settings.is_production
    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.APP_VERSION,
        debug=settings.APP_DEBUG,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url=f"{settings.API_V1_PREFIX}/openapi.json" if docs_enabled else None,
    )
    app.state.settings = settings

    # Added before the request-id middleware so it runs inside it (and inside CORS): its 413 response
    # gets the request id, security headers and CORS headers like every other error.
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=settings.REQUEST_BODY_MAX_BYTES,
        exempt=re.compile(rf"^{re.escape(settings.API_V1_PREFIX)}/knowledge/documents/[^/]+/upload$"),
    )
    register_middleware(app)
    # Added last so it is the outermost middleware and also covers error responses.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", REQUEST_ID_HEADER, CSRF_HEADER],
        expose_headers=[REQUEST_ID_HEADER],
        max_age=600,
    )
    register_exception_handlers(app)
    register_database_exception_handlers(app)
    app.include_router(api_router, prefix=settings.API_V1_PREFIX)
    return app


app = create_app()
