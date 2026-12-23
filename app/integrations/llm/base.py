"""Provider-neutral contracts for chat and embedding models.

Business modules (rag, conversation, agents) depend on these protocols only.
Concrete adapters (e.g. ``integrations/llm/anthropic.py``) implement them and
are selected from settings (``LLM_PROVIDER`` / ``EMBEDDING_PROVIDER``) in one
factory, so no provider SDK is imported anywhere else.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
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


# --- Embeddings (Stage 3.6) ----------------------------------------------------------------------

InputType = Literal["document", "query"]
Execution = Literal["local", "remote"]


@dataclass(frozen=True, slots=True)
class EmbeddingModelInfo:
    """What a configured embedding model is.

    ``provider`` / ``model`` / ``revision`` / ``dimensions`` define its embedding space: vectors
    from different spaces must never be mixed or compared. ``revision`` is the exact weights
    (e.g. a Hugging Face commit hash) when the provider can tell; remote APIs usually cannot.
    """

    provider: str
    model: str
    dimensions: int
    max_input_tokens: int  # per text, as counted by ``count_tokens`` (special tokens included)
    max_batch_size: int  # texts per ``embed_documents`` call
    max_batch_tokens: int  # tokens per ``embed_documents`` call
    input_types: tuple[InputType, ...] = ("document",)
    revision: str | None = None
    tokenizer: str = "unknown"  # what ``count_tokens`` uses, recorded with every run
    execution: Execution = "remote"  # "local": inference on this machine, no content leaves it
    details: Mapping[str, str] = field(default_factory=dict)  # e.g. device, dtype (recorded)


@dataclass(frozen=True, slots=True)
class EmbeddingResult:
    vectors: list[list[float]]
    model: str  # as reported by the provider
    usage_tokens: int | None = None  # as reported by the provider, when available
    request_id: str | None = None


class EmbeddingProviderError(Exception):
    """A provider call failed. ``retryable``: transient (rate limit, timeout, 5xx, a model
    download interrupted); otherwise permanent (bad request, authentication, unknown model, a
    dimension mismatch, a missing dependency) and never retried."""

    def __init__(self, code: str, message: str, *, retryable: bool, retry_after: float | None = None):
        super().__init__(code)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after


class EmbeddingProvider(Protocol):
    """Provider-neutral embedding contract. Business code (``app.modules.embeddings``) depends
    only on this; model files, request formats, authentication and HTTP details stay in the
    adapter (``app/integrations/llm/<provider>.py``), selected by ``create_embedding_provider``.

    ``load`` is called by the embedding worker before anything else (never at application
    start): a local adapter downloads / loads its model there, a remote adapter may do nothing.
    It must be idempotent and safe to call again after a failure.
    """

    async def load(self) -> None: ...

    def get_model_info(self) -> EmbeddingModelInfo: ...

    def get_dimensions(self) -> int: ...

    def get_token_limit(self) -> int: ...

    def get_supported_input_types(self) -> tuple[InputType, ...]: ...

    def count_tokens(self, texts: list[str]) -> list[int]:
        """Exact token count per text with the model's own tokenizer (after ``load``)."""
        ...

    async def embed_documents(
        self, texts: list[str], *, input_type: InputType = "document"
    ) -> EmbeddingResult: ...
