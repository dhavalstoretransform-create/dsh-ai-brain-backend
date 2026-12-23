"""LLM and embedding provider adapters. The only place provider SDKs may be imported.

``create_embedding_provider(settings)`` is the single factory that turns ``EMBEDDING_PROVIDER``
into an adapter. It never loads a model or opens a connection: the embedding worker calls
``provider.load()`` lazily. Credentials come only from settings (environment or secret manager).

Adding a provider (e.g. Hugging Face hosted inference, OpenAI, Voyage, another local model):
1. write ``app/integrations/llm/<name>.py`` implementing ``EmbeddingProvider`` (``base.py``):
   map its errors to ``EmbeddingProviderError`` (retryable or not), report its model, revision
   (when known), dimensions, limits and tokenizer in ``get_model_info``, and count tokens with
   the provider's tokenizer (a remote API without one may estimate conservatively);
2. add a builder to ``_BUILDERS`` below and the name to ``Settings.EMBEDDING_PROVIDER``;
3. add its settings (``EMBEDDING_API_KEY`` is already a masked secret for remote APIs).
Nothing in ``app.modules`` changes: embedding spaces keep different models apart.
"""

from collections.abc import Callable

from app.core.config import Settings
from app.integrations.llm.base import EmbeddingProvider


class EmbeddingNotConfiguredError(RuntimeError):
    """No usable embedding provider is configured (jobs fail instead of calling anything)."""


def _fake(settings: Settings) -> EmbeddingProvider:
    if settings.is_production:  # also refused by settings validation
        raise EmbeddingNotConfiguredError("The fake embedding provider is not allowed in production.")
    from app.integrations.llm.fake import FAKE_MODEL, FakeEmbeddingProvider

    return FakeEmbeddingProvider(
        model=settings.EMBEDDING_MODEL or FAKE_MODEL, dimensions=settings.EMBEDDING_DIMENSIONS or 256
    )


def _huggingface_local(settings: Settings) -> EmbeddingProvider:
    if not settings.EMBEDDING_MODEL or not settings.EMBEDDING_DIMENSIONS:  # also checked by settings
        raise EmbeddingNotConfiguredError("huggingface_local needs EMBEDDING_MODEL and EMBEDDING_DIMENSIONS.")
    from app.integrations.llm.huggingface_local import HuggingFaceLocalEmbeddingProvider, LocalModelOptions

    return HuggingFaceLocalEmbeddingProvider(
        LocalModelOptions(
            model=settings.EMBEDDING_MODEL,
            dimensions=settings.EMBEDDING_DIMENSIONS,
            revision=settings.EMBEDDING_MODEL_REVISION,
            device=settings.EMBEDDING_DEVICE,
            dtype=settings.EMBEDDING_DTYPE,
            cache_dir=settings.EMBEDDING_CACHE_DIR,
            allow_download=settings.EMBEDDING_ALLOW_DOWNLOAD,
            batch_size=settings.EMBEDDING_LOCAL_BATCH_SIZE,
            max_batch_tokens=settings.EMBEDDING_LOCAL_MAX_BATCH_TOKENS,
            max_seq_length=settings.EMBEDDING_MAX_SEQ_LENGTH,
            cpu_threads=settings.EMBEDDING_CPU_THREADS,
            gpu_memory_fraction=settings.EMBEDDING_GPU_MEMORY_FRACTION,
        )
    )


_BUILDERS: dict[str, Callable[[Settings], EmbeddingProvider]] = {
    "huggingface_local": _huggingface_local,
    "fake": _fake,
}


def create_embedding_provider(settings: Settings) -> EmbeddingProvider:
    name = (settings.EMBEDDING_PROVIDER or "").strip().lower()
    if not name:
        raise EmbeddingNotConfiguredError("EMBEDDING_PROVIDER is not set.")
    builder = _BUILDERS.get(name)
    if builder is None:
        raise EmbeddingNotConfiguredError(
            f"Unknown EMBEDDING_PROVIDER {name!r}; add an adapter in app/integrations/llm."
        )
    return builder(settings)
