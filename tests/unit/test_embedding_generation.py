"""Stage 3.6 embeddings: vector validation and storage format, batching, rate limiting, retries,
the fake provider, the provider factory and the per-job budget.

Every provider here is a local object: no network, no API key.
"""

import asyncio
import math
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.config import Environment
from app.integrations.llm import EmbeddingNotConfiguredError, create_embedding_provider
from app.integrations.llm.base import EmbeddingModelInfo, EmbeddingProviderError, EmbeddingResult, InputType
from app.integrations.llm.fake import FAKE_MODEL, FakeEmbeddingProvider, fake_vector
from app.modules.embeddings.generation import (
    EmbeddingGenerator,
    EmbeddingInput,
    GenerationFailed,
    GenerationLimits,
    RateLimiter,
    Usage,
    plan_batches,
)
from app.modules.embeddings.vectors import (
    InvalidVectorError,
    l2_normalize,
    pack,
    sha256,
    unpack,
    validate_vectors,
)
from app.modules.embeddings.worker import EmbeddingBudget, space_key
from tests.unit.test_config import make as make_settings

pytestmark = pytest.mark.anyio

DIMS = 8
INFO = EmbeddingModelInfo(
    provider="mock",
    model="mock-1",
    dimensions=DIMS,
    max_input_tokens=100,
    max_batch_size=4,
    max_batch_tokens=150,
)


def good(n: int = 1) -> list[list[float]]:
    return [[0.1 * (i + 1)] * DIMS for i in range(n)]


# --- vectors -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("vectors", "code"),
    [
        ("not a list", "vector_count_mismatch"),
        ([[0.1] * DIMS], "vector_count_mismatch"),  # 1 vector for 2 inputs
        ([[0.1] * DIMS, [0.1] * (DIMS - 1)], "vector_dimension_mismatch"),
        ([[0.1] * DIMS, "abc"], "vector_dimension_mismatch"),
        ([[0.1] * DIMS, [0.1] * (DIMS - 1) + ["x"]], "vector_not_numeric"),
        ([[0.1] * DIMS, [0.1] * (DIMS - 1) + [True]], "vector_not_numeric"),
        ([[0.1] * DIMS, [0.1] * (DIMS - 1) + [math.nan]], "vector_not_finite"),
        ([[0.1] * DIMS, [0.1] * (DIMS - 1) + [math.inf]], "vector_not_finite"),
        ([[0.1] * DIMS, [0.1] * (DIMS - 1) + [-math.inf]], "vector_not_finite"),
        ([[0.1] * DIMS, [0.1] * (DIMS - 1) + [1e39]], "vector_not_finite"),  # not representable in float32
        ([[0.1] * DIMS, [0.0] * DIMS], "vector_all_zero"),
    ],
)
def test_invalid_vectors_are_refused(vectors: object, code: str) -> None:
    with pytest.raises(InvalidVectorError) as error:
        validate_vectors(vectors, expected_count=2, dimensions=DIMS)
    assert error.value.code == code


def test_valid_vectors_are_accepted_as_floats() -> None:
    assert validate_vectors([[1] * DIMS, (0.5,) * DIMS], expected_count=2, dimensions=DIMS) == [
        [1.0] * DIMS,
        [0.5] * DIMS,
    ]


def test_vectors_are_stored_as_little_endian_float32() -> None:
    vector = [0.25, -1.5, 3.0, 0.0, 1e-3, -2.0, 0.5, 7.0]
    data = pack(vector)
    assert len(data) == DIMS * 4
    assert data[:4] == b"\x00\x00\x80\x3e"  # 0.25 little-endian
    assert unpack(data, DIMS) == pytest.approx(vector, rel=1e-6)
    assert sha256(data) == sha256(pack(vector))  # deterministic checksum
    with pytest.raises(InvalidVectorError):
        unpack(data[:-1], DIMS)


# --- batching ------------------------------------------------------------------------------------


def inputs(*tokens: int) -> list[EmbeddingInput]:
    return [EmbeddingInput(key=i, text=f"text {i}", tokens=t) for i, t in enumerate(tokens)]


def test_batches_respect_count_and_token_limits_of_provider_and_settings() -> None:
    batches = plan_batches(inputs(10, 10, 10, 10, 10, 10), INFO, GenerationLimits(batch_size=64))
    assert [len(b) for b in batches] == [4, 2]  # provider allows 4 texts per request
    batches = plan_batches(inputs(10, 10, 10), INFO, GenerationLimits(batch_size=2))
    assert [len(b) for b in batches] == [2, 1]  # setting is stricter
    batches = plan_batches(inputs(80, 80, 60, 20), INFO, GenerationLimits())
    assert [[i.key for i in b] for b in batches] == [[0], [1, 2], [3]]  # 150 tokens per request
    batches = plan_batches(inputs(30, 30, 30), INFO, GenerationLimits(batch_max_tokens=60))
    assert [len(b) for b in batches] == [2, 1]
    assert plan_batches([], INFO, GenerationLimits()) == []


def test_an_input_above_the_model_limit_is_a_permanent_failure() -> None:
    with pytest.raises(GenerationFailed) as error:
        plan_batches(inputs(10, 101), INFO, GenerationLimits())
    assert error.value.code == "input_too_long" and not error.value.retryable


# --- rate limiter --------------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


async def test_rate_limiter_waits_for_the_request_window() -> None:
    clock = FakeClock()
    limiter = RateLimiter(2, 1_000_000, clock=clock, sleep=clock.sleep)
    await limiter.acquire(1)
    clock.now += 10
    await limiter.acquire(1)
    assert clock.sleeps == []
    await limiter.acquire(1)  # third request in the minute waits until the first leaves
    assert clock.sleeps == [pytest.approx(50.0)]


async def test_rate_limiter_waits_for_the_token_window() -> None:
    clock = FakeClock()
    limiter = RateLimiter(1000, 100, clock=clock, sleep=clock.sleep)
    await limiter.acquire(80)
    await limiter.acquire(30)
    assert clock.sleeps == [pytest.approx(60.0)]
    await limiter.acquire(500)  # larger than the whole window: runs alone, never blocks forever
    assert len(clock.sleeps) == 2


# --- generator -----------------------------------------------------------------------------------


class ScriptedProvider:
    """Answers each call with the next scripted outcome (an exception or a vector factory)."""

    def __init__(self, *script: object, info: EmbeddingModelInfo = INFO):
        self.script = list(script)
        self.info = info
        self.calls: list[list[str]] = []

    def get_model_info(self) -> EmbeddingModelInfo:
        return self.info

    def get_dimensions(self) -> int:
        return self.info.dimensions

    def get_token_limit(self) -> int:
        return self.info.max_input_tokens

    def get_supported_input_types(self) -> tuple[InputType, ...]:
        return ("document",)

    async def embed_documents(
        self, texts: list[str], *, input_type: InputType = "document"
    ) -> EmbeddingResult:
        assert input_type == "document"
        self.calls.append(list(texts))
        outcome = self.script.pop(0) if self.script else "ok"
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "hang":
            await asyncio.sleep(10)
        if callable(outcome):
            return EmbeddingResult(vectors=outcome(len(texts)), model=self.info.model, usage_tokens=None)
        return EmbeddingResult(vectors=good(len(texts)), model=self.info.model, usage_tokens=7)


def generator(provider: ScriptedProvider, **limits: object) -> tuple[EmbeddingGenerator, list[float]]:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    config = GenerationLimits(**limits)  # type: ignore[arg-type]
    limiter = RateLimiter(10_000, 10_000_000, sleep=sleep)
    return EmbeddingGenerator(provider, config, limiter=limiter, sleep=sleep), sleeps


def transient(code: str = "rate_limited", retry_after: float | None = None) -> EmbeddingProviderError:
    return EmbeddingProviderError(code, "busy", retryable=True, retry_after=retry_after)


async def test_vectors_come_back_in_input_order_across_batches() -> None:
    provider = ScriptedProvider()
    gen, _ = generator(provider)
    usage = Usage()
    result = await gen.embed(inputs(10, 10, 10, 10, 10, 10), usage)
    assert sorted(result) == [0, 1, 2, 3, 4, 5]
    assert result[4] == pytest.approx(l2_normalize(good(2)[0]))  # first vector of the second batch
    assert all(math.isclose(math.fsum(x * x for x in v), 1.0) for v in result.values())  # unit length
    assert [len(c) for c in provider.calls] == [4, 2]
    assert (usage.requests, usage.retries, usage.failed_batches) == (2, 0, 0)
    assert usage.provider_tokens == 14 and usage.provider_models == {"mock-1"}


async def test_transient_errors_are_retried_with_exponential_backoff() -> None:
    provider = ScriptedProvider(transient(), transient("server_error"), "ok")
    gen, sleeps = generator(provider, backoff_base_seconds=1.0)
    usage = Usage()
    assert len(await gen.embed(inputs(10), usage)) == 1
    assert (usage.requests, usage.retries, usage.failed_batches) == (3, 2, 0)
    assert 1.0 <= sleeps[0] <= 1.1 and 2.0 <= sleeps[1] <= 2.2  # 1s, 2s (+ up to 10% jitter)


async def test_retry_after_from_the_provider_is_honoured() -> None:
    provider = ScriptedProvider(transient(retry_after=30.0), "ok")
    gen, sleeps = generator(provider)
    await gen.embed(inputs(10), Usage())
    assert 30.0 <= sleeps[0] <= 33.0


async def test_backoff_is_capped() -> None:
    provider = ScriptedProvider(transient(), transient(), transient(), "ok")
    gen, sleeps = generator(provider, backoff_base_seconds=10.0, backoff_max_seconds=15.0)
    await gen.embed(inputs(10), Usage())
    assert all(s <= 15.0 * 1.1 for s in sleeps)


async def test_retries_stop_after_max_attempts() -> None:
    provider = ScriptedProvider(*[transient()] * 5)
    gen, _ = generator(provider, max_attempts=3)
    usage = Usage()
    with pytest.raises(GenerationFailed) as error:
        await gen.embed(inputs(10), usage)
    assert error.value.code == "rate_limited" and error.value.retryable
    assert (usage.requests, usage.retries, usage.failed_batches) == (3, 2, 1)


async def test_permanent_errors_are_not_retried() -> None:
    provider = ScriptedProvider(EmbeddingProviderError("authentication_failed", "bad key", retryable=False))
    gen, sleeps = generator(provider)
    usage = Usage()
    with pytest.raises(GenerationFailed) as error:
        await gen.embed(inputs(10), usage)
    assert error.value.code == "authentication_failed" and not error.value.retryable
    assert usage.requests == 1 and sleeps == []


async def test_a_timeout_is_a_retryable_failure() -> None:
    provider = ScriptedProvider("hang", "hang")
    gen, _ = generator(provider, timeout_seconds=0.01, max_attempts=2)
    with pytest.raises(GenerationFailed) as error:
        await gen.embed(inputs(10), Usage())
    assert error.value.code == "provider_timeout" and error.value.retryable


@pytest.mark.parametrize(
    "bad",
    [
        lambda n: good(n)[:-1],  # one vector missing
        lambda n: [[0.1] * (DIMS + 1)] * n,  # wrong dimensions
        lambda n: [[math.nan] * DIMS] * n,
        lambda n: [[0.0] * DIMS] * n,
    ],
)
async def test_an_invalid_response_fails_at_once_and_returns_nothing(bad: object) -> None:
    provider = ScriptedProvider(bad, "ok")
    gen, _ = generator(provider)
    usage = Usage()
    with pytest.raises(GenerationFailed) as error:
        await gen.embed(inputs(10, 10), usage)
    assert error.value.code.startswith("vector_") and not error.value.retryable
    assert usage.requests == 1 and usage.failed_batches == 1  # never retried, never accepted


async def test_a_failure_in_a_later_batch_returns_no_partial_result() -> None:
    provider = ScriptedProvider("ok", EmbeddingProviderError("bad_request", "no", retryable=False))
    gen, _ = generator(provider)
    with pytest.raises(GenerationFailed):
        await gen.embed(inputs(10, 10, 10, 10, 10), Usage())
    assert len(provider.calls) == 2


# --- fake provider and factory -------------------------------------------------------------------


async def test_fake_provider_is_deterministic_and_unit_length() -> None:
    provider = FakeEmbeddingProvider(dimensions=16)
    first = await provider.embed_documents(["alpha", "beta"])
    second = await provider.embed_documents(["alpha"])
    assert first.vectors[0] == second.vectors[0] == fake_vector("alpha", 16)
    assert first.vectors[0] != first.vectors[1]
    assert all(math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0) for vec in first.vectors)
    validate_vectors(first.vectors, expected_count=2, dimensions=16)
    assert provider.get_dimensions() == 16 and provider.get_token_limit() == 8191
    assert provider.get_supported_input_types() == ("document", "query")
    assert provider.get_model_info().model == FAKE_MODEL and provider.calls == [["alpha", "beta"], ["alpha"]]


def test_factory_builds_only_configured_providers() -> None:
    with pytest.raises(EmbeddingNotConfiguredError):
        create_embedding_provider(make_settings())
    with pytest.raises(ValidationError):  # unknown providers are refused at start-up
        make_settings(EMBEDDING_PROVIDER="unknown-vendor")
    provider = create_embedding_provider(
        make_settings(EMBEDDING_PROVIDER="fake", EMBEDDING_MODEL="fake-x", EMBEDDING_DIMENSIONS=32)
    )
    info = provider.get_model_info()
    assert (info.provider, info.model, info.dimensions) == ("fake", "fake-x", 32)


def test_fake_provider_is_refused_in_production() -> None:
    with pytest.raises(ValidationError):
        make_settings(APP_ENV=Environment.PRODUCTION, QDRANT_API_KEY="q" * 32, EMBEDDING_PROVIDER="fake")


def test_embedding_api_key_is_secret_and_empty_values_mean_unset() -> None:
    settings = make_settings(EMBEDDING_API_KEY="sk-test-not-real-0123456789", EMBEDDING_PROVIDER="")
    assert "sk-test-not-real" not in repr(settings)
    assert settings.EMBEDDING_PROVIDER is None
    assert make_settings(EMBEDDING_API_KEY="").EMBEDDING_API_KEY is None


# --- embedding space and budget ------------------------------------------------------------------


def test_space_key_separates_provider_model_dimensions_and_input_version() -> None:
    key = space_key(INFO, "1")
    assert key == "mock:mock-1:8:in1"
    assert space_key(EmbeddingModelInfo("mock", "mock-1", 16, 100, 4, 150), "1") != key
    assert space_key(EmbeddingModelInfo("mock", "mock-2", 8, 100, 4, 150), "1") != key
    assert space_key(INFO, "2") != key
    odd = space_key(EmbeddingModelInfo("Vendor", "Model Large@v2", 8, 100, 4, 150), "1")
    assert odd == "vendor:model-large-v2:8:in1"  # lower case, safe characters only


def test_budget_estimates_cost_from_the_configured_price() -> None:
    assert EmbeddingBudget().estimate(1_000_000) is None  # no price, no guess
    budget = EmbeddingBudget(price_per_million_tokens=0.02)
    assert budget.estimate(1_000_000) == Decimal("0.020000")
    assert budget.estimate(1234) == Decimal("0.000025")
