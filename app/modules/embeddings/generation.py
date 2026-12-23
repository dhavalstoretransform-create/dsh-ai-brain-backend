"""Provider calls for one embedding job: batching, rate limiting, retries, validation, usage.

Pure logic over an ``EmbeddingProvider`` (no database), so every failure mode is unit-tested
with mocked providers.

* Batches respect the provider's texts-per-request and tokens-per-request limits and the
  configured ones; a single text above the model's input limit is a permanent failure.
* A per-process limiter spaces requests to stay within requests/minute and tokens/minute.
* Transient errors (rate limit, timeout, 5xx) are retried with exponential backoff (honouring
  ``retry_after``) up to ``max_attempts`` per batch; permanent errors stop at once.
* Every response is validated (count, dimensions, finite, non-zero) before it is accepted,
  then L2-normalised (``vectors.NORMALIZATION``), whatever the provider returned.
"""

import asyncio
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from app.integrations.llm.base import EmbeddingModelInfo, EmbeddingProvider, EmbeddingProviderError
from app.modules.embeddings.vectors import InvalidVectorError, l2_normalize, validate_vectors


class GenerationFailed(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class GenerationLimits:
    batch_size: int = 64
    batch_max_tokens: int = 100_000
    requests_per_minute: int = 300
    tokens_per_minute: int = 500_000
    timeout_seconds: float = 60.0
    max_attempts: int = 4
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 60.0


@dataclass(slots=True)
class Usage:
    requests: int = 0
    retries: int = 0
    failed_batches: int = 0
    provider_tokens: int | None = None
    provider_models: set[str] = field(default_factory=set)
    provider_ms: int = 0  # wall time inside provider calls (local inference time for local models)


@dataclass(frozen=True, slots=True)
class EmbeddingInput:
    key: int  # caller's identifier (position)
    text: str
    tokens: int


def plan_batches(
    items: list[EmbeddingInput], info: EmbeddingModelInfo, limits: GenerationLimits
) -> list[list[EmbeddingInput]]:
    size = max(1, min(limits.batch_size, info.max_batch_size))
    budget = max(1, min(limits.batch_max_tokens, info.max_batch_tokens))
    batches: list[list[EmbeddingInput]] = []
    current: list[EmbeddingInput] = []
    tokens = 0
    for item in items:
        if item.tokens > info.max_input_tokens:
            raise GenerationFailed("input_too_long", "A chunk exceeds the embedding model's input limit.")
        if current and (len(current) >= size or tokens + item.tokens > budget):
            batches.append(current)
            current, tokens = [], 0
        current.append(item)
        tokens += item.tokens
    if current:
        batches.append(current)
    return batches


class RateLimiter:
    """Sliding one-minute window over requests and tokens (per worker process)."""

    def __init__(
        self,
        requests_per_minute: int,
        tokens_per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._rpm = requests_per_minute
        self._tpm = tokens_per_minute
        self._clock = clock
        self._sleep = sleep
        self._events: deque[tuple[float, int]] = deque()

    async def acquire(self, tokens: int) -> None:
        tokens = min(tokens, self._tpm)  # a batch larger than the window still runs, alone
        while True:
            now = self._clock()
            while self._events and now - self._events[0][0] >= 60.0:
                self._events.popleft()
            used = sum(t for _, t in self._events)
            if len(self._events) < self._rpm and used + tokens <= self._tpm:
                self._events.append((now, tokens))
                return
            wait = 60.0 - (now - self._events[0][0]) if self._events else 0.05
            await self._sleep(max(wait, 0.05))


class EmbeddingGenerator:
    def __init__(
        self,
        provider: EmbeddingProvider,
        limits: GenerationLimits,
        *,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.provider = provider
        self.info = provider.get_model_info()
        self.limits = limits
        self.limiter = limiter or RateLimiter(
            limits.requests_per_minute, limits.tokens_per_minute, sleep=sleep
        )
        self._sleep = sleep

    async def embed(self, items: list[EmbeddingInput], usage: Usage) -> dict[int, list[float]]:
        vectors: dict[int, list[float]] = {}
        for batch in plan_batches(items, self.info, self.limits):
            for key, vector in zip([i.key for i in batch], await self._batch(batch, usage), strict=True):
                vectors[key] = vector
        return vectors

    async def _batch(self, batch: list[EmbeddingInput], usage: Usage) -> list[list[float]]:
        texts = [item.text for item in batch]
        tokens = sum(item.tokens for item in batch)
        attempt = 0
        while True:
            attempt += 1
            await self.limiter.acquire(tokens)
            usage.requests += 1
            started = time.monotonic()
            try:
                result = await asyncio.wait_for(
                    self.provider.embed_documents(texts, input_type="document"), self.limits.timeout_seconds
                )
                vectors = validate_vectors(
                    result.vectors, expected_count=len(batch), dimensions=self.info.dimensions
                )
                vectors = [l2_normalize(v) for v in vectors]
            except TimeoutError:
                usage.provider_ms += int((time.monotonic() - started) * 1000)
                error = EmbeddingProviderError(
                    "provider_timeout", "The provider did not answer in time.", retryable=True
                )
            except EmbeddingProviderError as exc:
                usage.provider_ms += int((time.monotonic() - started) * 1000)
                error = exc
            except InvalidVectorError as exc:  # a malformed response is never accepted or retried
                usage.failed_batches += 1
                raise GenerationFailed(exc.code, exc.message) from None
            else:
                usage.provider_ms += int((time.monotonic() - started) * 1000)
                if result.usage_tokens is not None:
                    usage.provider_tokens = (usage.provider_tokens or 0) + result.usage_tokens
                usage.provider_models.add(result.model)
                return vectors
            if not error.retryable or attempt >= self.limits.max_attempts:
                usage.failed_batches += 1
                raise GenerationFailed(error.code[:64], error.message, retryable=error.retryable)
            usage.retries += 1
            delay = min(
                self.limits.backoff_base_seconds * 2 ** (attempt - 1), self.limits.backoff_max_seconds
            )
            delay = max(delay, error.retry_after or 0.0) * (1 + random.random() * 0.1)  # noqa: S311 - jitter
            await self._sleep(delay)
