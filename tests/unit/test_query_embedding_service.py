"""Stage 3.8.3 query embedding service: API contract, authentication, limits and failures.

The model is a stub (no download, no torch). Requests go through Starlette's TestClient with a
loopback peer address, except where a non-loopback peer is the point of the test.
"""

import asyncio
import logging
import math
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.integrations.llm.base import EmbeddingModelInfo, EmbeddingProviderError, EmbeddingResult
from app.integrations.llm.fake import fake_vector
from app.modules.query_embedding.service import (
    ModelStatus,
    ServiceBusyError,
    ServiceConfigError,
    ServiceState,
    create_query_embedding_app,
    embed_query,
)
from tests.unit.test_config import make

TOKEN = "query-embedding-service-token-0123456789-abcdef"
REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
MODEL = "BAAI/bge-m3"
DIMS = 1024
QUERY = "How do I book a coaching session?"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
LOOPBACK = ("127.0.0.1", 50123)
EMBED = "/internal/v1/embeddings/query"


class StubProvider:
    """Stands in for HuggingFaceLocalEmbeddingProvider: same protocol, controllable behaviour."""

    def __init__(
        self,
        *,
        revision: str | None = REVISION,
        load_error: BaseException | None = None,
        load_delay: float = 0.0,
        embed_delay: float = 0.0,
        output: Any = None,
        embed_error: BaseException | None = None,
        scale: float = 1.0,
    ):
        self.revision = revision
        self.load_error = load_error
        self.load_delay = load_delay
        self.embed_delay = embed_delay
        self.output = output
        self.embed_error = embed_error
        self.scale = scale
        self.loads = 0
        self.calls: list[list[str]] = []

    async def load(self) -> None:
        self.loads += 1
        await asyncio.sleep(self.load_delay)
        if self.load_error is not None:
            raise self.load_error

    def get_model_info(self) -> EmbeddingModelInfo:
        return EmbeddingModelInfo(
            provider="huggingface_local",
            model=MODEL,
            dimensions=DIMS,
            max_input_tokens=1024,
            max_batch_size=4096,
            max_batch_tokens=10_000_000,
            revision=self.revision,
            execution="local",
            details={"device": "cpu", "dtype": "float32"},
        )

    def get_dimensions(self) -> int:
        return DIMS

    def get_token_limit(self) -> int:
        return 1024

    def get_supported_input_types(self) -> tuple[str, ...]:
        return ("document",)

    def count_tokens(self, texts: list[str]) -> list[int]:
        return [len(t.split()) + 2 for t in texts]

    async def embed_documents(self, texts: list[str], *, input_type: str = "document") -> EmbeddingResult:
        assert input_type == "document"  # the exact document path
        self.calls.append(list(texts))
        await asyncio.sleep(self.embed_delay)
        if self.embed_error is not None:
            raise self.embed_error
        if self.output is not None:
            return EmbeddingResult(vectors=self.output, model=MODEL)
        vectors = [[v * self.scale for v in fake_vector(t, DIMS)] for t in texts]
        return EmbeddingResult(vectors=vectors, model=MODEL, usage_tokens=sum(self.count_tokens(texts)))


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "EMBEDDING_PROVIDER": "huggingface_local",
        "EMBEDDING_MODEL": MODEL,
        "EMBEDDING_DIMENSIONS": DIMS,
        "EMBEDDING_MODEL_REVISION": REVISION,
        "QUERY_EMBEDDING_SERVICE_TOKEN": TOKEN,
    }
    return make(**(values | overrides))


def wait_until(client: TestClient, wanted: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        body = client.get("/internal/v1/ready", headers=AUTH).json()
        if body["status"] == wanted or time.monotonic() > deadline:
            return body
        time.sleep(0.01)


@pytest.fixture
def stub() -> StubProvider:
    return StubProvider()


@pytest.fixture
def client(stub: StubProvider) -> Iterator[TestClient]:
    app = create_query_embedding_app(settings(), stub)
    with TestClient(app, client=LOOPBACK) as test_client:
        assert wait_until(test_client, "ready")["status"] == "ready"
        yield test_client


def norm(vector: list[float]) -> float:
    return math.sqrt(math.fsum(v * v for v in vector))


# --- Contract -------------------------------------------------------------------------------------


def test_a_valid_query_returns_one_unit_vector(client: TestClient, stub: StubProvider) -> None:
    response = client.post(EMBED, json={"query": QUERY}, headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["dimension"] == DIMS == len(body["embedding"])
    assert all(math.isfinite(v) for v in body["embedding"])
    assert math.isclose(norm(body["embedding"]), 1.0, abs_tol=1e-9)
    assert (body["model"], body["model_revision"], body["provider"]) == (MODEL, REVISION, "huggingface_local")
    assert body["normalized"] is True and body["normalization"] == "l2"
    assert body["query_chars"] == len(QUERY) and body["query_tokens"] == len(QUERY.split()) + 2
    assert stub.calls[-1] == [QUERY]  # embedded through the document path, one text
    assert response.headers["X-Request-ID"]


def test_the_output_is_renormalised_like_document_vectors(stub: StubProvider) -> None:
    stub.scale = 3.0  # a provider returning non-unit vectors
    with TestClient(create_query_embedding_app(settings(), stub), client=LOOPBACK) as client:
        wait_until(client, "ready")
        body = client.post(EMBED, json={"query": QUERY}, headers=AUTH).json()
    assert math.isclose(norm(body["embedding"]), 1.0, abs_tol=1e-9)
    expected = fake_vector(QUERY, DIMS)  # unit vector: renormalising 3x it gives it back
    assert max(abs(a - b) for a, b in zip(body["embedding"], expected, strict=True)) < 1e-12


def test_the_query_is_normalised_before_embedding(client: TestClient, stub: StubProvider) -> None:
    response = client.post(EMBED, json={"query": "  How do I \ufb01nd\n\n my  invoice?\t"}, headers=AUTH)
    assert response.status_code == 200
    assert stub.calls[-1] == ["How do I find my invoice?"]
    assert response.json()["query_chars"] == len("How do I find my invoice?")


def test_repeated_queries_give_the_same_vector(client: TestClient) -> None:
    first = client.post(EMBED, json={"query": QUERY}, headers=AUTH).json()["embedding"]
    second = client.post(EMBED, json={"query": QUERY}, headers=AUTH).json()["embedding"]
    assert first == second


def test_model_metadata(client: TestClient) -> None:
    body = client.get("/internal/v1/model", headers=AUTH).json()
    assert body["status"] == "ready"
    assert (body["model"], body["model_revision"], body["dimension"]) == (MODEL, REVISION, DIMS)
    assert body["normalization"] == "l2" and body["execution"] == "local" and body["device"] == "cpu"
    assert body["max_query_chars"] == 2000 and body["load_ms"] is not None


def test_health_needs_no_token_and_says_nothing(client: TestClient) -> None:
    response = client.get("/internal/v1/health")
    assert response.status_code == 200 and response.json() == {"status": "alive"}


def test_no_documentation_or_schema_is_served(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json", "/internal/v1/openapi.json"):
        assert client.get(path, headers=AUTH).status_code == 404


def test_callers_cannot_choose_a_model(client: TestClient) -> None:
    response = client.post(EMBED, json={"query": QUERY, "model": "other/model"}, headers=AUTH)
    assert response.status_code == 422 and response.json()["error"]["code"] == "validation_error"


# --- Validation -------------------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["", "   ", "\n\t", "\u200b\ufeff", "\x00\x01"])
def test_empty_queries_are_refused(client: TestClient, stub: StubProvider, query: str) -> None:
    calls = len(stub.calls)
    response = client.post(EMBED, json={"query": query}, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"]["code"] in {"query_empty", "validation_error"}
    assert len(stub.calls) == calls


@pytest.mark.parametrize(
    "body",
    [{}, {"query": 42}, {"query": None}, {"query": ["a"]}, {"text": QUERY}, [QUERY]],
)
def test_invalid_bodies_are_refused(client: TestClient, body: Any) -> None:
    response = client.post(EMBED, json=body, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert QUERY not in response.text  # input is never echoed


def test_malformed_json_is_refused(client: TestClient) -> None:
    response = client.post(EMBED, content=b"{not json", headers=AUTH | {"Content-Type": "application/json"})
    assert response.status_code == 422


def test_an_oversized_query_is_refused(client: TestClient, stub: StubProvider) -> None:
    calls = len(stub.calls)
    response = client.post(EMBED, json={"query": "word " * 500}, headers=AUTH)  # 2499 chars > 2000
    assert response.status_code == 422 and response.json()["error"]["code"] == "query_too_long"
    assert len(stub.calls) == calls


def test_a_query_over_the_token_limit_is_refused(stub: StubProvider) -> None:
    with TestClient(create_query_embedding_app(settings(), stub), client=LOOPBACK) as client:
        wait_until(client, "ready")
        stub.embed_error = EmbeddingProviderError("input_too_long", "too long", retryable=False)
        response = client.post(EMBED, json={"query": QUERY}, headers=AUTH)
    assert response.status_code == 422 and response.json()["error"]["code"] == "query_too_long"


def test_bodies_over_the_size_limit_are_refused(client: TestClient) -> None:
    big = '{"query": "' + "a" * 20_000 + '"}'
    response = client.post(EMBED, content=big, headers=AUTH | {"Content-Type": "application/json"})
    assert response.status_code == 413 and response.json()["error"]["code"] == "request_too_large"

    def chunks() -> Iterator[bytes]:  # no Content-Length: counted while streaming
        yield b'{"query": "'
        for _ in range(10):
            yield b"a" * 2000
        yield b'"}'

    streamed = client.post(EMBED, content=chunks(), headers=AUTH | {"Content-Type": "application/json"})
    assert streamed.status_code == 413


# --- Authentication and peers ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token-wrong-token-wrong-token"},
        {"Authorization": f"Bearer {TOKEN}x"},
        {"Authorization": f"Bearer {TOKEN[:-1]}"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": TOKEN},
        {"Authorization": "Bearer "},
        {"X-Api-Key": TOKEN},
    ],
)
def test_missing_or_invalid_credentials_are_refused(
    client: TestClient, stub: StubProvider, headers: dict
) -> None:
    calls = len(stub.calls)
    for method, path in (("POST", EMBED), ("GET", "/internal/v1/ready"), ("GET", "/internal/v1/model")):
        response = client.request(method, path, json={"query": QUERY}, headers=headers)
        assert response.status_code == 401, (path, headers)
        assert response.json()["error"]["code"] == "not_authenticated"
        assert TOKEN not in response.text
    assert len(stub.calls) == calls


def test_authentication_is_checked_before_the_body(client: TestClient) -> None:
    for content in (b"{not json", b"x" * 100_000):
        response = client.post(EMBED, content=content, headers={"Content-Type": "application/json"})
        assert response.status_code == 401


def test_non_loopback_peers_are_refused_even_with_the_token(stub: StubProvider) -> None:
    app = create_query_embedding_app(settings(), stub)
    for peer in ("10.0.0.7", "192.168.1.20", "8.8.8.8", "testclient"):
        with TestClient(app, client=(peer, 40000)) as remote:
            for path in ("/internal/v1/health", "/internal/v1/ready"):
                assert remote.get(path, headers=AUTH).status_code == 403
            assert remote.post(EMBED, json={"query": QUERY}, headers=AUTH).status_code == 403
    assert stub.calls == [["Warm-up query for the embedding model."]] * len(stub.calls)


def test_forwarded_headers_do_not_make_a_remote_peer_local(stub: StubProvider) -> None:
    app = create_query_embedding_app(settings(), stub)
    with TestClient(app, client=("10.0.0.7", 40000)) as remote:
        response = remote.get(
            "/internal/v1/ready", headers=AUTH | {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}
        )
    assert response.status_code == 403


def test_ipv6_loopback_is_accepted(stub: StubProvider) -> None:
    with TestClient(create_query_embedding_app(settings(), stub), client=("::1", 40000)) as client:
        assert client.get("/internal/v1/health").status_code == 200


# --- Model loading and failures ---------------------------------------------------------------------


def test_the_model_loads_once_and_is_warmed_up(client: TestClient, stub: StubProvider) -> None:
    for _ in range(3):
        client.post(EMBED, json={"query": QUERY}, headers=AUTH)
    assert stub.loads == 1
    assert stub.calls[0] == ["Warm-up query for the embedding model."]


def test_queries_wait_for_the_model(stub: StubProvider) -> None:
    stub.load_delay = 0.5
    with TestClient(create_query_embedding_app(settings(), stub), client=LOOPBACK) as client:
        ready = client.get("/internal/v1/ready", headers=AUTH)
        assert ready.status_code == 503 and ready.json()["status"] == "loading"
        assert client.get("/internal/v1/health").status_code == 200  # liveness answers while loading
        response = client.post(EMBED, json={"query": QUERY}, headers=AUTH)
        assert response.status_code == 503 and response.json()["error"]["code"] == "model_unavailable"
        assert wait_until(client, "ready")["status"] == "ready"
        assert client.post(EMBED, json={"query": QUERY}, headers=AUTH).status_code == 200


@pytest.mark.parametrize(
    ("provider", "code"),
    [
        (
            StubProvider(load_error=EmbeddingProviderError("model_not_cached", "x", retryable=False)),
            "model_not_cached",
        ),
        (StubProvider(load_error=RuntimeError("weights corrupt at /secret/path")), "model_load_failed"),
        (StubProvider(revision="0" * 40), "revision_mismatch"),
        (StubProvider(output=[[float("nan")] * DIMS]), "model_load_failed"),
    ],
)
def test_initialisation_failures_leave_the_service_up_but_not_ready(
    provider: StubProvider, code: str, caplog: pytest.LogCaptureFixture
) -> None:
    with TestClient(create_query_embedding_app(settings(), provider), client=LOOPBACK) as client:
        body = wait_until(client, "failed")
        ready = client.get("/internal/v1/ready", headers=AUTH)
        response = client.post(EMBED, json={"query": QUERY}, headers=AUTH)
        health = client.get("/internal/v1/health")
    assert body["status"] == "failed" and body["error"] == code
    assert ready.status_code == 503
    assert response.status_code == 503 and response.json()["error"]["code"] == "model_unavailable"
    assert health.status_code == 200
    assert "/secret/path" not in ready.text + response.text + caplog.text


def test_a_slow_inference_times_out(stub: StubProvider) -> None:
    with TestClient(
        create_query_embedding_app(settings(QUERY_EMBEDDING_TIMEOUT_SECONDS=0.5), stub), client=LOOPBACK
    ) as client:
        wait_until(client, "ready")
        stub.embed_delay = 2.0
        started = time.monotonic()
        response = client.post(EMBED, json={"query": QUERY}, headers=AUTH)
        elapsed = time.monotonic() - started
    assert response.status_code == 504 and response.json()["error"]["code"] == "embedding_timeout"
    assert elapsed < 1.9


@pytest.mark.parametrize(
    "output",
    [
        [[float("nan")] * DIMS],
        [[float("inf")] + [0.0] * (DIMS - 1)],
        [[0.0] * DIMS],
        [[0.1] * 512],
        [],
        [[0.1] * DIMS, [0.1] * DIMS],
    ],
)
def test_invalid_model_output_is_never_returned(stub: StubProvider, output: Any) -> None:
    with TestClient(create_query_embedding_app(settings(), stub), client=LOOPBACK) as client:
        wait_until(client, "ready")
        stub.output = output
        response = client.post(EMBED, json={"query": QUERY}, headers=AUTH)
    assert response.status_code == 503 and response.json()["error"]["code"] == "embedding_failed"
    assert "embedding" not in response.json()


def test_provider_errors_are_reported_safely(stub: StubProvider) -> None:
    with TestClient(create_query_embedding_app(settings(), stub), client=LOOPBACK) as client:
        wait_until(client, "ready")
        stub.embed_error = EmbeddingProviderError(
            "inference_failed", "CUDA kernel at 0xdeadbeef", retryable=False
        )
        failed = client.post(EMBED, json={"query": QUERY}, headers=AUTH)
        stub.embed_error = RuntimeError("Traceback: secret internals")
        crashed = client.post(EMBED, json={"query": QUERY}, headers=AUTH)
    assert failed.status_code == 503 and failed.json()["error"]["code"] == "embedding_failed"
    assert crashed.status_code == 500 and crashed.json()["error"]["code"] == "internal_error"
    assert "deadbeef" not in failed.text and "secret internals" not in crashed.text


@pytest.mark.anyio
async def test_admission_is_bounded() -> None:
    state = ServiceState(settings=settings(QUERY_EMBEDDING_MAX_PENDING=2), provider=StubProvider())
    state.status = ModelStatus.READY
    state.pending = 2
    with pytest.raises(ServiceBusyError) as busy:
        await embed_query(state, QUERY)
    assert busy.value.status_code == 429 and busy.value.headers == {"Retry-After": "1"}


@pytest.mark.anyio
async def test_concurrent_queries_run_one_at_a_time() -> None:
    stub = StubProvider(embed_delay=0.05)
    state = ServiceState(settings=settings(QUERY_EMBEDDING_MAX_PENDING=3), provider=stub)
    state.status = ModelStatus.READY
    running = 0
    peak = 0
    original = stub.embed_documents

    async def tracked(texts: list[str], **kwargs: Any) -> EmbeddingResult:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            return await original(texts, **kwargs)
        finally:
            running -= 1

    stub.embed_documents = tracked  # type: ignore[method-assign]
    results = await asyncio.gather(
        *(embed_query(state, f"{QUERY} {i}") for i in range(5)), return_exceptions=True
    )
    assert peak == 1
    assert sum(isinstance(r, ServiceBusyError) for r in results) == 2  # 3 admitted, 2 refused at once
    assert state.pending == 0


# --- Lifecycle and configuration ----------------------------------------------------------------------


def test_shutdown_stops_a_load_in_progress(stub: StubProvider) -> None:
    stub.load_delay = 30
    app = create_query_embedding_app(settings(), stub)
    started = time.monotonic()
    with TestClient(app, client=LOOPBACK):
        pass
    assert time.monotonic() - started < 5
    assert app.state.query_embedding.status is ModelStatus.STOPPING


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"QUERY_EMBEDDING_SERVICE_TOKEN": None}, "QUERY_EMBEDDING_SERVICE_TOKEN"),
        ({"EMBEDDING_PROVIDER": None}, "EMBEDDING_PROVIDER"),
        ({"EMBEDDING_MODEL_REVISION": None}, "EMBEDDING_MODEL_REVISION"),
    ],
)
def test_the_service_refuses_to_start_without_safe_settings(overrides: dict, needle: str) -> None:
    with pytest.raises(ServiceConfigError, match=needle) as error:
        create_query_embedding_app(settings(**overrides), StubProvider())
    assert TOKEN not in str(error.value)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "example.com", "10.0.0.1"])  # noqa: S104 - must be refused
def test_only_loopback_bind_addresses_are_accepted(host: str) -> None:
    with pytest.raises(ValueError, match="QUERY_EMBEDDING_HOST"):
        settings(QUERY_EMBEDDING_HOST=host)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "LOCALHOST"])
def test_loopback_bind_addresses(host: str) -> None:
    assert settings(QUERY_EMBEDDING_HOST=host).QUERY_EMBEDDING_HOST == host.lower()


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8090",
        "http://10.0.0.5:8090",
        "http://embeddings.example.com",
        "http://user:pw@127.0.0.1:8090",
        "http://127.0.0.1:8090/path",
        "http://127.0.0.1:8090?x=1",
    ],
)
def test_the_client_url_must_be_plain_loopback(url: str) -> None:
    with pytest.raises(ValueError, match="QUERY_EMBEDDING_URL"):
        settings(QUERY_EMBEDDING_URL=url)


@pytest.mark.parametrize("token", ["short", "change-me", "x" * 31])
def test_weak_tokens_are_refused_without_echoing_them(token: str) -> None:
    with pytest.raises(ValueError) as error:
        settings(QUERY_EMBEDDING_SERVICE_TOKEN=token)
    assert "QUERY_EMBEDDING_SERVICE_TOKEN" in str(error.value)
    assert token not in str(error.value).replace("QUERY_EMBEDDING_SERVICE_TOKEN", "")


def test_service_and_audit_secrets_are_scrubbed_from_logs() -> None:
    hmac_key, old_key = "audit-hmac-key-0123456789abcdef-xyz", "previous-audit-key-0123456789abcdef"
    configured = settings(
        RETRIEVAL_AUDIT_HMAC_KEY=hmac_key, RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS=f"k0:{old_key}"
    )
    secrets = configured.sensitive_values()
    assert {TOKEN, hmac_key, old_key} <= set(secrets)
    assert TOKEN not in repr(configured)


# --- Logs ----------------------------------------------------------------------------------------------


def test_logs_never_contain_the_query_or_the_token(
    stub: StubProvider, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    secret_query = "confidential salary question for jane doe"
    with TestClient(create_query_embedding_app(settings(), stub), client=LOOPBACK) as client:
        wait_until(client, "ready")
        client.post(EMBED, json={"query": secret_query}, headers=AUTH)
        client.post(
            EMBED,
            json={"query": secret_query},
            headers={"Authorization": "Bearer guessed-token-value-1234567890"},
        )
        client.post(EMBED, json={"query": secret_query * 100}, headers=AUTH)
        client.post(EMBED, json={"query": 7}, headers=AUTH)
    text = caplog.text
    assert "query_embedding.request outcome=ok" in text
    assert "query_embedding.auth_failed reason=invalid" in text
    for secret in (secret_query, "jane doe", TOKEN, "guessed-token-value"):
        assert secret not in text
