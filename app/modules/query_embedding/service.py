"""The query embedding service (Stage 3.8.3): loads the embedding model once and embeds queries.

Compatibility with document embeddings (Stage 3.6) is by construction, not by a second
implementation. The service uses the same provider adapter (``create_embedding_provider``, so
``BAAI/bge-m3`` at the pinned ``EMBEDDING_MODEL_REVISION`` through sentence-transformers: CLS
pooling and the model's own L2 ``Normalize`` module). It calls the same ``embed_documents`` path
with one text, then the same ``validate_vectors`` and ``l2_normalize`` steps the embedding worker
applies. BGE-M3 dense retrieval uses no query instruction, so a query is embedded exactly like a
chunk of text. Callers cannot choose a model: the service serves the one it was started with and
reports its identity, so the client can refuse a mismatch.

HTTP interface (loopback only, see ``app.workers.query_embedder``):

* ``GET  /internal/v1/health``            liveness, no authentication, no details;
* ``GET  /internal/v1/ready``             readiness: 200 once the model is loaded and warmed up,
                                          503 while loading or after a failed load;
* ``GET  /internal/v1/model``             model identity and configuration;
* ``POST /internal/v1/embeddings/query``  ``{"query": "..."}`` -> one 1024-dimension unit vector.

Every route except liveness needs ``Authorization: Bearer <QUERY_EMBEDDING_SERVICE_TOKEN>``
(compared in constant time). The guard runs before the body is read, so an unauthenticated
caller learns nothing, not even whether the body is valid. Requests from a non-loopback peer are
refused whatever the bind address. Bodies are capped (``QUERY_EMBEDDING_MAX_REQUEST_BYTES``).

Load and concurrency. The model loads in the background at start-up, so liveness answers while
the weights load. One fixed query is embedded as a warm-up before the service reports ready. One
inference runs at a time (the model is not shared between threads). At most
``QUERY_EMBEDDING_MAX_PENDING`` requests are admitted (running or waiting); more get 429 at once,
so the queue and its memory stay bounded. Each request has ``QUERY_EMBEDDING_TIMEOUT_SECONDS``
for waiting plus inference; on timeout it gets 504, and the forward pass already running in its
thread finishes (PyTorch cannot interrupt one) before the next starts.

Logs carry lengths, token counts, latency and outcome codes: never the query, never the token.
"""

import asyncio
import contextlib
import hmac
import ipaddress
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from fastapi import FastAPI, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from app.core.config import Settings
from app.core.exceptions import AppError, error_response, register_exception_handlers
from app.core.middleware import register_middleware
from app.integrations.llm.base import EmbeddingProvider, EmbeddingProviderError
from app.modules.embeddings.vectors import NORMALIZATION, InvalidVectorError, l2_normalize, validate_vectors
from app.modules.retrieval.query import QUERY_NORMALIZER_VERSION, normalize_query

logger = logging.getLogger("app.query_embedding")

PREFIX = "/internal/v1"
HEALTH_PATH = f"{PREFIX}/health"
WARM_UP_TEXT = "Warm-up query for the embedding model."
ProviderFactory = Callable[[Settings], EmbeddingProvider]


# --- Errors (same JSON shape as the main API: {"error": {"code", "message", "request_id"}}) -------


class QueryEmptyError(AppError):
    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "query_empty"
    message = "The query is empty after normalisation."


class QueryTooLongError(AppError):
    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "query_too_long"
    message = "The query is too long."


class ModelUnavailableError(AppError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "model_unavailable"
    message = "The embedding model is not ready."


class ServiceBusyError(AppError):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    code = "service_busy"
    message = "Too many queries are waiting. Try again shortly."

    def __init__(self) -> None:
        super().__init__(headers={"Retry-After": "1"})


class EmbeddingTimeoutError(AppError):
    status_code = status.HTTP_504_GATEWAY_TIMEOUT
    code = "embedding_timeout"
    message = "The query could not be embedded in time."


class EmbeddingFailedError(AppError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "embedding_failed"
    message = "The query could not be embedded."


class ServiceConfigError(RuntimeError):
    """The service cannot start safely with these settings (message names settings, never values)."""


def check_service_settings(settings: Settings) -> None:
    """Fail closed: refuse to run without a token, a provider, or (for a local model) a pinned revision."""
    if settings.QUERY_EMBEDDING_SERVICE_TOKEN is None:
        raise ServiceConfigError("QUERY_EMBEDDING_SERVICE_TOKEN is not set: the service will not start.")
    if not settings.EMBEDDING_PROVIDER or not settings.EMBEDDING_MODEL or not settings.EMBEDDING_DIMENSIONS:
        raise ServiceConfigError("EMBEDDING_PROVIDER, EMBEDDING_MODEL and EMBEDDING_DIMENSIONS must be set.")
    if settings.EMBEDDING_PROVIDER == "huggingface_local" and not settings.EMBEDDING_MODEL_REVISION:
        raise ServiceConfigError("EMBEDDING_MODEL_REVISION must pin the model weights (a commit hash).")


# --- Schemas ------------------------------------------------------------------------------------------


class QueryEmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: StrictStr = Field(min_length=1)


class QueryEmbeddingResponse(BaseModel):
    embedding: list[float]
    dimension: int
    provider: str
    model: str
    model_revision: str | None
    normalized: bool
    normalization: str
    query_normalizer_version: str
    query_chars: int
    query_tokens: int | None
    latency_ms: float


class ModelResponse(BaseModel):
    status: str
    provider: str
    model: str
    model_revision: str | None
    dimension: int
    normalization: str
    execution: str
    device: str | None
    dtype: str | None
    max_seq_length: int
    max_query_chars: int
    query_normalizer_version: str
    load_ms: int | None


class ReadyResponse(BaseModel):
    status: str
    error: str | None = None
    model: str
    model_revision: str | None
    dimension: int


# --- State ----------------------------------------------------------------------------------------------


class ModelStatus(StrEnum):
    LOADING = "loading"
    READY = "ready"
    FAILED = "failed"
    STOPPING = "stopping"


@dataclass(slots=True)
class ServiceState:
    settings: Settings
    provider: EmbeddingProvider
    status: ModelStatus = ModelStatus.LOADING
    error_code: str | None = None
    load_ms: int | None = None
    pending: int = 0
    inference: asyncio.Lock = field(default_factory=asyncio.Lock)
    loader: asyncio.Task[None] | None = None


async def load_model(state: ServiceState) -> None:
    """Load, verify and warm up the model once. Any failure leaves the service up but not ready."""
    settings = state.settings
    started = time.monotonic()
    try:
        await state.provider.load()
        info = state.provider.get_model_info()
        expected_revision = settings.EMBEDDING_MODEL_REVISION
        if info.model != settings.EMBEDDING_MODEL or info.dimensions != settings.EMBEDDING_DIMENSIONS:
            raise EmbeddingProviderError(
                "model_mismatch", "The loaded model is not the configured one.", retryable=False
            )
        if expected_revision and info.revision != expected_revision:
            raise EmbeddingProviderError(
                "revision_mismatch", "The loaded weights are not the pinned revision.", retryable=False
            )
        await _embed_text(state, WARM_UP_TEXT)  # first inference is slow; also checks the output
    except asyncio.CancelledError:
        raise
    except EmbeddingProviderError as exc:
        state.status, state.error_code = ModelStatus.FAILED, exc.code
        logger.error("query_embedding.model_load_failed code=%s", exc.code)
        return
    except Exception as exc:  # noqa: BLE001 - reported as a code only
        state.status, state.error_code = ModelStatus.FAILED, "model_load_failed"
        logger.error("query_embedding.model_load_failed code=model_load_failed error=%s", type(exc).__name__)
        return
    state.load_ms = int((time.monotonic() - started) * 1000)
    state.status = ModelStatus.READY
    info = state.provider.get_model_info()
    logger.info(
        "query_embedding.ready model=%s revision=%s dimension=%s device=%s load_ms=%s",
        info.model,
        info.revision,
        info.dimensions,
        info.details.get("device"),
        state.load_ms,
    )


async def _embed_text(state: ServiceState, text: str) -> tuple[list[float], int | None]:
    dimensions = state.provider.get_dimensions()
    result = await state.provider.embed_documents([text])
    vector = validate_vectors(result.vectors, expected_count=1, dimensions=dimensions)[0]
    return l2_normalize(vector), result.usage_tokens


async def embed_query(state: ServiceState, query: str) -> QueryEmbeddingResponse:
    text = normalize_query(query)
    if not text:
        raise QueryEmptyError()
    if len(text) > state.settings.QUERY_EMBEDDING_MAX_QUERY_CHARS:
        raise QueryTooLongError()
    if state.status is not ModelStatus.READY:
        raise ModelUnavailableError()
    if state.pending >= state.settings.QUERY_EMBEDDING_MAX_PENDING:
        logger.warning("query_embedding.busy pending=%s", state.pending)
        raise ServiceBusyError()
    state.pending += 1
    started = time.perf_counter()
    outcome = "ok"
    try:
        async with asyncio.timeout(state.settings.QUERY_EMBEDDING_TIMEOUT_SECONDS):
            async with state.inference:
                vector, tokens = await _embed_text(state, text)
    except TimeoutError:
        outcome = "timeout"
        raise EmbeddingTimeoutError() from None
    except EmbeddingProviderError as exc:
        outcome = exc.code
        if exc.code == "input_too_long":
            raise QueryTooLongError() from None
        if exc.code == "model_not_loaded":
            raise ModelUnavailableError() from None
        raise EmbeddingFailedError() from None
    except InvalidVectorError as exc:
        outcome = exc.code
        raise EmbeddingFailedError() from None
    finally:
        state.pending -= 1
        latency = (time.perf_counter() - started) * 1000
        log = logger.info if outcome == "ok" else logger.warning
        log("query_embedding.request outcome=%s chars=%s latency_ms=%.1f", outcome, len(text), latency)
    info = state.provider.get_model_info()
    return QueryEmbeddingResponse(
        embedding=vector,
        dimension=len(vector),
        provider=info.provider,
        model=info.model,
        model_revision=info.revision,
        normalized=True,
        normalization=NORMALIZATION,
        query_normalizer_version=QUERY_NORMALIZER_VERSION,
        query_chars=len(text),
        query_tokens=tokens,
        latency_ms=round(latency, 1),
    )


# --- Guard: loopback peers, bearer token, body size (runs before routing and body parsing) -------------

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


class RequestTooLargeError(AppError):
    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    code = "request_too_large"
    message = "The request body is too large."


def _is_loopback(host: str | None) -> bool:
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ServiceGuard:
    """Pure ASGI middleware: peer address, authentication and body size are checked here."""

    def __init__(
        self, app: Callable[[Scope, Receive, Send], Awaitable[None]], *, token: bytes, max_bytes: int
    ):
        self.app = app
        self.token = token
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        if not _is_loopback(client[0] if client else None):
            logger.warning("query_embedding.refused reason=non_loopback_peer")
            await error_response(403, "permission_denied", "Not allowed.")(scope, receive, send)
            return
        if scope["path"] != HEALTH_PATH and not self._authenticated(scope):
            await error_response(
                401,
                "not_authenticated",
                "Authentication is required.",
                headers={"WWW-Authenticate": "Bearer"},
            )(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > self.max_bytes):
            await error_response(413, RequestTooLargeError.code, RequestTooLargeError.message)(
                scope, receive, send
            )
            return
        # Read the whole (small) body here, counting bytes, so a body without Content-Length or
        # with a false one is refused with 413 before the application parses anything.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":  # client went away
                return
            body += message.get("body", b"")
            if len(body) > self.max_bytes:
                await error_response(413, RequestTooLargeError.code, RequestTooLargeError.message)(
                    scope, receive, send
                )
                return
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    def _authenticated(self, scope: Scope) -> bool:
        value = b""
        for name, header in scope.get("headers") or []:
            if name == b"authorization":
                value = header
                break
        scheme, _, presented = value.partition(b" ")
        ok = (
            scheme.lower() == b"bearer"
            and bool(presented)
            and hmac.compare_digest(presented.strip(), self.token)
        )
        if not ok:
            logger.warning("query_embedding.auth_failed reason=%s", "missing" if not value else "invalid")
        return ok


# --- App -------------------------------------------------------------------------------------------------


def create_query_embedding_app(
    settings: Settings,
    provider: EmbeddingProvider | None = None,
    *,
    provider_factory: ProviderFactory | None = None,
) -> FastAPI:
    """The service app. ``provider`` (tests) or ``provider_factory`` replaces the configured one."""
    check_service_settings(settings)
    token = settings.QUERY_EMBEDDING_SERVICE_TOKEN
    assert token is not None
    if provider is None:
        if provider_factory is None:
            from app.integrations.llm import create_embedding_provider

            provider_factory = create_embedding_provider
        provider = provider_factory(settings)
    state = ServiceState(settings=settings, provider=provider)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger.info("query_embedding.starting model=%s", settings.EMBEDDING_MODEL)
        state.loader = asyncio.create_task(load_model(state))
        try:
            yield
        finally:
            state.status = ModelStatus.STOPPING
            if state.loader is not None and not state.loader.done():
                state.loader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await state.loader
            async with state.inference:  # let a running inference finish before exiting
                pass
            logger.info("query_embedding.stopped")

    app = FastAPI(
        title="DSH AI Brain query embedding service",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.query_embedding = state
    register_exception_handlers(app)
    app.add_middleware(
        ServiceGuard,
        token=token.get_secret_value().encode(),
        max_bytes=settings.QUERY_EMBEDDING_MAX_REQUEST_BYTES,
    )
    register_middleware(app)  # outermost: request ids and security headers on every response

    def model_identity() -> dict[str, Any]:
        info = provider.get_model_info()
        return {"model": info.model, "model_revision": info.revision, "dimension": info.dimensions}

    @app.get(HEALTH_PATH)
    async def health() -> dict[str, str]:
        return {"status": "alive"}

    @app.get(f"{PREFIX}/ready", response_model=ReadyResponse)
    async def ready(response: Response) -> ReadyResponse:
        if state.status is not ModelStatus.READY:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return ReadyResponse(status=state.status.value, error=state.error_code, **model_identity())

    @app.get(f"{PREFIX}/model", response_model=ModelResponse)
    async def model() -> ModelResponse:
        info = provider.get_model_info()
        return ModelResponse(
            status=state.status.value,
            provider=info.provider,
            model=info.model,
            model_revision=info.revision,
            dimension=info.dimensions,
            normalization=NORMALIZATION,
            execution=info.execution,
            device=info.details.get("device"),
            dtype=info.details.get("dtype"),
            max_seq_length=info.max_input_tokens,
            max_query_chars=settings.QUERY_EMBEDDING_MAX_QUERY_CHARS,
            query_normalizer_version=QUERY_NORMALIZER_VERSION,
            load_ms=state.load_ms,
        )

    @app.post(f"{PREFIX}/embeddings/query", response_model=QueryEmbeddingResponse)
    async def embed(body: QueryEmbeddingRequest) -> QueryEmbeddingResponse:
        return await embed_query(state, body.query)

    return app
