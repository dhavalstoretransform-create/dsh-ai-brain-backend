"""Client for the query embedding service (Stage 3.8.3), used by the main API.

The API never loads a model and never imports torch: it asks the loopback service
(``app.workers.query_embedder``) for one vector per query. Every call sends the bearer token.
Every answer is checked before use, and anything unexpected is refused, never repaired:

* the service reports the configured model, revision and dimension (``EMBEDDING_MODEL``,
  ``EMBEDDING_MODEL_REVISION``, ``EMBEDDING_DIMENSIONS``): a mismatch means the vector is in
  another embedding space and must not be compared with stored document vectors;
* the vector has exactly that many finite numbers (no NaN or infinity, not all zero);
* its L2 norm is 1 within ``NORM_TOLERANCE``.

Failures become application errors with safe messages (503, 504, 502, or 422 for a bad query).
The query and the token are never logged; log lines carry the outcome code and HTTP status only.
"""

import logging
import math
import time
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import status
from pydantic import SecretStr

from app.core.config import Settings
from app.core.exceptions import AppError, InvalidInputError
from app.core.logging import request_id_ctx
from app.core.middleware import REQUEST_ID_HEADER
from app.modules.embeddings.vectors import InvalidVectorError, validate_vectors
from app.modules.retrieval.query import normalize_query

logger = logging.getLogger(__name__)

QUERY_PATH = "/internal/v1/embeddings/query"
READY_PATH = "/internal/v1/ready"
NORM_TOLERANCE = 1e-3


class QueryEmbeddingError(AppError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "query_embedding_unavailable"
    message = "Search is temporarily unavailable. Please try again shortly."


class QueryEmbeddingTimeoutError(QueryEmbeddingError):
    status_code = status.HTTP_504_GATEWAY_TIMEOUT
    code = "query_embedding_timeout"
    message = "Search took too long. Please try again."


class QueryEmbeddingBusyError(QueryEmbeddingError):
    code = "query_embedding_busy"
    message = "Search is busy. Please try again shortly."

    def __init__(self) -> None:
        super().__init__(headers={"Retry-After": "1"})


class QueryEmbeddingInvalidResponseError(QueryEmbeddingError):
    status_code = status.HTTP_502_BAD_GATEWAY
    code = "query_embedding_invalid_response"
    message = "Search is temporarily unavailable. Please try again shortly."


@dataclass(frozen=True, slots=True)
class QueryEmbedding:
    vector: list[float]
    provider: str
    model: str
    model_revision: str | None
    dimension: int
    query_chars: int
    query_tokens: int | None
    latency_ms: float  # round trip measured by the client


class QueryEmbeddingClient:
    def __init__(
        self,
        *,
        base_url: str,
        token: SecretStr | None,
        expected_model: str,
        expected_dimension: int,
        expected_revision: str | None,
        max_query_chars: int,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._token = token
        self.expected_model = expected_model
        self.expected_dimension = expected_dimension
        self.expected_revision = expected_revision
        self.max_query_chars = max_query_chars
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
            follow_redirects=False,
            trust_env=False,  # never route the token through a proxy from the environment
        )

    @classmethod
    def from_settings(cls, settings: Settings, **kwargs: Any) -> "QueryEmbeddingClient | None":
        """``None`` when no embedding model is configured (nothing to compare vectors with)."""
        if not settings.EMBEDDING_MODEL or not settings.EMBEDDING_DIMENSIONS:
            return None
        return cls(
            base_url=settings.QUERY_EMBEDDING_URL,
            token=settings.QUERY_EMBEDDING_SERVICE_TOKEN,
            expected_model=settings.EMBEDDING_MODEL,
            expected_dimension=settings.EMBEDDING_DIMENSIONS,
            expected_revision=settings.EMBEDDING_MODEL_REVISION,
            max_query_chars=settings.QUERY_EMBEDDING_MAX_QUERY_CHARS,
            timeout_seconds=settings.QUERY_EMBEDDING_CLIENT_TIMEOUT_SECONDS,
            **kwargs,
        )

    async def close(self) -> None:
        await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            logger.error("query_embedding.client_error reason=token_not_configured")
            raise QueryEmbeddingError()
        headers = {"Authorization": f"Bearer {self._token.get_secret_value()}"}
        if request_id := request_id_ctx.get():
            headers[REQUEST_ID_HEADER] = request_id
        return headers

    async def ready(self) -> bool:
        """True when the service answers and its model is loaded (never raises)."""
        try:
            response = await self._http.get(READY_PATH, headers=self._headers())
        except (httpx.HTTPError, QueryEmbeddingError):
            return False
        return response.status_code == 200

    async def embed(self, query: str) -> QueryEmbedding:
        text = normalize_query(query)
        if not text:
            raise InvalidInputError("query", "The query is empty.")
        if len(text) > self.max_query_chars:
            raise InvalidInputError("query", f"The query is longer than {self.max_query_chars} characters.")
        headers = self._headers()
        started = time.perf_counter()
        try:
            response = await self._http.post(QUERY_PATH, json={"query": text}, headers=headers)
        except httpx.TimeoutException:
            logger.warning("query_embedding.client_error reason=timeout")
            raise QueryEmbeddingTimeoutError() from None
        except httpx.HTTPError as exc:
            logger.warning("query_embedding.client_error reason=connection error=%s", type(exc).__name__)
            raise QueryEmbeddingError() from None
        latency = (time.perf_counter() - started) * 1000
        if response.status_code != 200:
            raise self._error_for(response)
        result = self._validated(response, text)
        return QueryEmbedding(**result, latency_ms=round(latency, 1))

    def _error_for(self, response: httpx.Response) -> AppError:
        code = _error_code(response)
        logger.warning("query_embedding.client_error reason=%s status=%s", code, response.status_code)
        if response.status_code == 422 and code in {"query_empty", "query_too_long", "validation_error"}:
            return InvalidInputError(
                "query",
                "The query is empty or too long." if code != "validation_error" else "The query is invalid.",
            )
        if response.status_code == 429:
            return QueryEmbeddingBusyError()
        if response.status_code == 504:
            return QueryEmbeddingTimeoutError()
        if response.status_code in {401, 403}:  # misconfigured token: an operator problem
            logger.error("query_embedding.client_error reason=service_refused_credentials")
        return QueryEmbeddingError()

    def _validated(self, response: httpx.Response, text: str) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError:
            return self._invalid("not_json")
        if not isinstance(body, dict):
            return self._invalid("not_an_object")
        if body.get("model") != self.expected_model:
            return self._invalid("model_mismatch")
        if self.expected_revision is not None and body.get("model_revision") != self.expected_revision:
            return self._invalid("revision_mismatch")
        if body.get("dimension") != self.expected_dimension or body.get("normalized") is not True:
            return self._invalid("dimension_mismatch")
        try:
            (vector,) = validate_vectors(
                [body.get("embedding")], expected_count=1, dimensions=self.expected_dimension
            )
        except InvalidVectorError as exc:
            return self._invalid(exc.code)
        if abs(math.sqrt(math.fsum(v * v for v in vector)) - 1.0) > NORM_TOLERANCE:
            return self._invalid("vector_not_normalized")
        tokens = body.get("query_tokens")
        return {
            "vector": vector,
            "provider": str(body.get("provider", "")),
            "model": self.expected_model,
            "model_revision": body.get("model_revision"),
            "dimension": self.expected_dimension,
            "query_chars": len(text),
            "query_tokens": tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else None,
        }

    def _invalid(self, reason: str) -> Any:
        logger.error("query_embedding.client_error reason=invalid_response detail=%s", reason)
        raise QueryEmbeddingInvalidResponseError()


def _error_code(response: httpx.Response) -> str:
    try:
        error = response.json().get("error", {})
        code = error.get("code") if isinstance(error, dict) else None
    except (ValueError, AttributeError):
        return "unknown"
    return code if isinstance(code, str) and code.isidentifier() else "unknown"
