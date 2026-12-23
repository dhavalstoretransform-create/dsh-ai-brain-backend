"""Deterministic fake embedding provider (``EMBEDDING_PROVIDER=fake``): development and tests.

Each vector is derived from the SHA-256 of the input text (unit length), so identical text
always gives the identical vector and no network or API key is involved. The vectors carry no
meaning: never use this provider for real retrieval (it is refused in production).
"""

import hashlib
import math
import struct

from app.integrations.llm.base import EmbeddingModelInfo, EmbeddingResult, InputType
from app.modules.chunking.tokenizer import TOKENIZER_NAME, get_tokenizer

FAKE_MODEL = "fake-embedding-v1"


class FakeEmbeddingProvider:
    def __init__(self, *, model: str = FAKE_MODEL, dimensions: int = 256, max_input_tokens: int = 8191):
        self._info = EmbeddingModelInfo(
            provider="fake",
            model=model,
            dimensions=dimensions,
            max_input_tokens=max_input_tokens,
            max_batch_size=256,
            max_batch_tokens=300_000,
            input_types=("document", "query"),
            tokenizer=TOKENIZER_NAME,
            execution="local",
        )
        self.calls: list[list[str]] = []  # inspected by tests (texts are never logged)
        self.loads = 0

    async def load(self) -> None:
        self.loads += 1  # nothing to load; counted so tests can check the worker calls it

    def count_tokens(self, texts: list[str]) -> list[int]:
        tokenizer = get_tokenizer()
        return [tokenizer.count(text) for text in texts]

    def get_model_info(self) -> EmbeddingModelInfo:
        return self._info

    def get_dimensions(self) -> int:
        return self._info.dimensions

    def get_token_limit(self) -> int:
        return self._info.max_input_tokens

    def get_supported_input_types(self) -> tuple[InputType, ...]:
        return self._info.input_types

    async def embed_documents(
        self, texts: list[str], *, input_type: InputType = "document"
    ) -> EmbeddingResult:
        self.calls.append(list(texts))
        return EmbeddingResult(
            vectors=[fake_vector(text, self._info.dimensions) for text in texts],
            model=self._info.model,
            usage_tokens=sum(max(1, len(text) // 4) for text in texts),
        )


def fake_vector(text: str, dimensions: int) -> list[float]:
    values: list[float] = []
    counter = 0
    while len(values) < dimensions:
        digest = hashlib.sha256(f"{counter}:{text}".encode()).digest()
        values.extend(v / 2**31 - 1.0 for v in struct.unpack("<8I", digest))
        counter += 1
    vector = values[:dimensions]
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]
