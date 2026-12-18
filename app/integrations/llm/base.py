"""Provider-neutral contracts for chat and embedding models.

Business modules (rag, conversation, agents) depend on these protocols only.
Concrete adapters (e.g. ``integrations/llm/anthropic.py``) implement them and
are selected from settings (``LLM_PROVIDER`` / ``EMBEDDING_PROVIDER``) in one
factory, so no provider SDK is imported anywhere else.
"""

from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str


@dataclass(frozen=True, slots=True)
class ChatResult:
    content: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


class ChatModel(Protocol):
    async def generate(
        self, messages: list[ChatMessage], *, max_tokens: int, temperature: float = 0.0
    ) -> ChatResult: ...


class EmbeddingModel(Protocol):
    @property
    def dimensions(self) -> int: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...
