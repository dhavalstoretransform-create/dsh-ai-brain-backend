"""Stage 3.8.3 API-side client: authentication, response validation and error mapping.

The service is replaced by ``httpx.MockTransport``; no network, no model.
"""

import json
import logging
import math
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.exceptions import AppError, InvalidInputError
from app.integrations.llm.fake import fake_vector
from app.integrations.query_embedding import (
    QueryEmbeddingBusyError,
    QueryEmbeddingClient,
    QueryEmbeddingError,
    QueryEmbeddingInvalidResponseError,
    QueryEmbeddingTimeoutError,
)
from tests.unit.test_config import make

pytestmark = pytest.mark.anyio

TOKEN = "query-embedding-service-token-0123456789-abcdef"
MODEL = "BAAI/bge-m3"
REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
DIMS = 1024
QUERY = "How do I book a coaching session?"


def good_body(text: str = QUERY, **overrides: Any) -> dict[str, Any]:
    body = {
        "embedding": fake_vector(text, DIMS),
        "dimension": DIMS,
        "provider": "huggingface_local",
        "model": MODEL,
        "model_revision": REVISION,
        "normalized": True,
        "normalization": "l2",
        "query_normalizer_version": "1",
        "query_chars": len(text),
        "query_tokens": 9,
        "latency_ms": 12.5,
    }
    return body | overrides


Handler = Callable[[httpx.Request], httpx.Response]


def client_for(handler: Handler, *, token: str | None = TOKEN, **overrides: Any) -> QueryEmbeddingClient:
    values: dict[str, Any] = {
        "base_url": "http://127.0.0.1:8090",
        "token": SecretStr(token) if token else None,
        "expected_model": MODEL,
        "expected_dimension": DIMS,
        "expected_revision": REVISION,
        "max_query_chars": 2000,
        "timeout_seconds": 5,
        "transport": httpx.MockTransport(handler),
    }
    return QueryEmbeddingClient(**(values | overrides))


def respond(body: Any, status: int = 200) -> Handler:
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return lambda request: httpx.Response(
        status, content=content, headers={"Content-Type": "application/json"}
    )


async def test_a_valid_response_is_returned() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(good_body())(request)

    client = client_for(handler)
    result = await client.embed(f"  {QUERY}\n")
    await client.close()

    assert len(result.vector) == DIMS and result.dimension == DIMS
    assert math.isclose(math.fsum(v * v for v in result.vector), 1.0, abs_tol=1e-9)
    assert (result.model, result.model_revision, result.query_tokens) == (MODEL, REVISION, 9)
    (request,) = seen
    assert request.url.path == "/internal/v1/embeddings/query" and request.method == "POST"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {"query": QUERY}  # normalised before sending


async def test_the_request_id_is_forwarded() -> None:
    from app.core.logging import request_id_ctx

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(good_body())(request)

    token = request_id_ctx.set("req-0123456789")
    try:
        await client_for(handler).embed(QUERY)
    finally:
        request_id_ctx.reset(token)
    assert seen[0].headers["X-Request-ID"] == "req-0123456789"


NAN = b'{"embedding": [NaN' + b", 0.0" * (DIMS - 1) + b'], "dimension": 1024, "model": "BAAI/bge-m3", '
NAN += b'"model_revision": "' + REVISION.encode() + b'", "normalized": true}'


@pytest.mark.parametrize(
    "body",
    [
        good_body(embedding=fake_vector(QUERY, 512)),
        good_body(embedding=fake_vector(QUERY, DIMS)[:-1]),
        good_body(dimension=768),
        good_body(embedding=[0.0] * DIMS),
        good_body(embedding=[v * 2 for v in fake_vector(QUERY, DIMS)]),  # not unit length
        good_body(embedding=[1e39] + [0.0] * (DIMS - 1)),  # not a float32
        good_body(embedding=["0.1"] * DIMS),
        good_body(embedding=[True] * DIMS),
        good_body(embedding=None),
        good_body(model="intfloat/e5-large"),
        good_body(model_revision="0" * 40),
        good_body(normalized=False),
        {"error": "not what we expected"},
        [1, 2, 3],
        b"<html>gateway</html>",
        NAN,
        NAN.replace(b"NaN", b"Infinity"),
    ],
)
async def test_invalid_responses_are_refused(body: Any) -> None:
    with pytest.raises(QueryEmbeddingInvalidResponseError) as error:
        await client_for(respond(body)).embed(QUERY)
    assert error.value.status_code == 502


async def test_revision_is_not_checked_when_none_is_pinned() -> None:
    result = await client_for(respond(good_body(model_revision=None)), expected_revision=None).embed(QUERY)
    assert result.model_revision is None


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (422, "query_too_long", InvalidInputError),
        (422, "query_empty", InvalidInputError),
        (422, "validation_error", InvalidInputError),
        (429, "service_busy", QueryEmbeddingBusyError),
        (504, "embedding_timeout", QueryEmbeddingTimeoutError),
        (503, "model_unavailable", QueryEmbeddingError),
        (503, "embedding_failed", QueryEmbeddingError),
        (401, "not_authenticated", QueryEmbeddingError),
        (403, "permission_denied", QueryEmbeddingError),
        (413, "request_too_large", QueryEmbeddingError),
        (500, "internal_error", QueryEmbeddingError),
    ],
)
async def test_service_errors_become_controlled_errors(
    status: int, code: str, expected: type[AppError]
) -> None:
    body = {"error": {"code": code, "message": "service detail /internal/path"}}
    with pytest.raises(expected) as error:
        await client_for(respond(body, status)).embed(QUERY)
    assert "/internal/path" not in error.value.message
    if expected is QueryEmbeddingError:
        assert type(error.value) is QueryEmbeddingError and error.value.status_code == 503


async def test_timeouts_and_connection_errors() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(QueryEmbeddingTimeoutError) as timeout:
        await client_for(slow).embed(QUERY)
    assert timeout.value.status_code == 504
    with pytest.raises(QueryEmbeddingError) as down:
        await client_for(refused).embed(QUERY)
    assert down.value.status_code == 503 and down.value.code == "query_embedding_unavailable"


async def test_nothing_is_sent_without_a_token() -> None:
    sent: list[httpx.Request] = []
    with pytest.raises(QueryEmbeddingError):
        await client_for(lambda r: sent.append(r) or respond(good_body())(r), token=None).embed(QUERY)
    assert sent == []


@pytest.mark.parametrize("query", ["", "   ", "\u200b", "x" * 2001])
async def test_invalid_queries_are_refused_locally(query: str) -> None:
    sent: list[httpx.Request] = []
    with pytest.raises(InvalidInputError):
        await client_for(lambda r: sent.append(r) or respond(good_body())(r)).embed(query)
    assert sent == []


async def test_ready() -> None:
    assert await client_for(respond({"status": "ready"})).ready() is True
    assert await client_for(respond({"status": "loading"}, 503)).ready() is False
    assert await client_for(respond({}), token=None).ready() is False

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    assert await client_for(refused).ready() is False


async def test_logs_never_contain_the_query_or_the_token(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    secret = "confidential salary question for jane doe"
    for handler in (
        respond(good_body(secret)),
        respond({"error": {"code": "query_too_long"}}, 422),
        respond(good_body(dimension=3)),
        respond({"error": {"code": "not_authenticated"}}, 401),
    ):
        try:
            await client_for(handler).embed(secret)
        except AppError:
            pass
    assert "query_embedding.client_error" in caplog.text
    assert secret not in caplog.text and "jane doe" not in caplog.text and TOKEN not in caplog.text


def test_from_settings() -> None:
    assert QueryEmbeddingClient.from_settings(make()) is None  # no embedding model configured
    client = QueryEmbeddingClient.from_settings(
        make(
            EMBEDDING_PROVIDER="huggingface_local",
            EMBEDDING_MODEL=MODEL,
            EMBEDDING_DIMENSIONS=DIMS,
            EMBEDDING_MODEL_REVISION=REVISION,
            QUERY_EMBEDDING_SERVICE_TOKEN=TOKEN,
            QUERY_EMBEDDING_URL="http://localhost:9001/",
        )
    )
    assert client is not None
    assert (client.expected_model, client.expected_dimension, client.expected_revision) == (
        MODEL,
        DIMS,
        REVISION,
    )
    assert str(client._http.base_url) == "http://localhost:9001"
