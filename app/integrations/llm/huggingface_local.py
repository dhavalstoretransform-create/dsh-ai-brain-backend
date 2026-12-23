"""Local Hugging Face embedding models through sentence-transformers (``huggingface_local``).

Primary model: ``BAAI/bge-m3`` (MIT licence), dense embeddings only (1024 dimensions, CLS
pooling, L2-normalised). Its sparse and ColBERT outputs are not used in Stage 3.6.

* **Lazy.** Nothing is imported or downloaded when this module is imported or the provider is
  built: the embedding worker calls ``load()`` before its first job. The API process never
  loads a model (and does not need torch installed).
* **Download once, then cache.** Weights are fetched from the Hugging Face Hub into the local
  cache (``EMBEDDING_CACHE_DIR`` or ``~/.cache/huggingface``) on the first ``load()``; later
  loads read the cache. Only the files the dense model needs are fetched (no ONNX copy, no
  sparse / ColBERT heads). ``EMBEDDING_ALLOW_DOWNLOAD=false`` reads the cache only (offline).
* **Exact weights.** The resolved commit hash is reported as the model revision, so a change of
  weights becomes a new embedding space; pin it with ``EMBEDDING_MODEL_REVISION``.
* **Local inference only.** Text is tokenised and embedded in this process on the CPU or GPU;
  no document content is sent anywhere. No API key. Remote code is never trusted.
* **Memory.** Each ``embed_documents`` call is split into forward passes of at most
  ``EMBEDDING_LOCAL_BATCH_SIZE`` texts and ``EMBEDDING_LOCAL_MAX_BATCH_TOKENS`` padded tokens.
  An out-of-memory pass is retried in halves; a single text that still does not fit fails.
* **Cancellation.** Inference runs in a worker thread (heartbeats keep running). When the
  awaiting call is cancelled (timeout, lost lease) the thread stops after the current pass.
"""

import asyncio
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.integrations.llm.base import EmbeddingModelInfo, EmbeddingProviderError, EmbeddingResult, InputType

logger = logging.getLogger("app.embedder.huggingface_local")

PROVIDER = "huggingface_local"
# Files a sentence-transformers dense model needs. Weight files: safetensors when published,
# otherwise the PyTorch file (loaded by transformers with torch's weights-only unpickler).
_ALLOW_PATTERNS = (
    "*.json",
    "sentencepiece.bpe.model",
    "*.safetensors",
    "pytorch_model.bin",
    "1_Pooling/*",
    "2_Normalize/*",
)
_IGNORE_PATTERNS = ("onnx/*", "openvino/*", "*.onnx", "*.onnx_data", "colbert_linear.pt", "sparse_linear.pt")


@dataclass(frozen=True, slots=True)
class LocalModelOptions:
    model: str
    dimensions: int
    revision: str | None = None
    device: str = "auto"
    dtype: str = "float32"
    cache_dir: str | None = None
    allow_download: bool = True
    batch_size: int = 8  # texts per forward pass
    max_batch_tokens: int = 8192  # padded tokens per forward pass
    max_seq_length: int = 1024  # longest accepted input, special tokens included
    cpu_threads: int | None = None
    gpu_memory_fraction: float | None = None


@dataclass(slots=True)
class LoadedModel:
    model: Any  # sentence_transformers.SentenceTransformer (or a test double)
    revision: str | None
    device: str
    details: dict[str, str] = field(default_factory=dict)


class _Cancelled(Exception):
    pass


class HuggingFaceLocalEmbeddingProvider:
    def __init__(
        self,
        options: LocalModelOptions,
        *,
        loader: Callable[[LocalModelOptions], LoadedModel] | None = None,
    ):
        self.options = options
        self._loader = loader or load_sentence_transformer
        self._loaded: LoadedModel | None = None
        self._load_lock = asyncio.Lock()
        self._model_lock = threading.Lock()  # one inference at a time per process
        self.load_ms: int | None = None

    # --- Loading ---------------------------------------------------------------------------

    async def load(self) -> None:
        if self._loaded is not None:
            return
        async with self._load_lock:
            if self._loaded is not None:
                return
            started = time.monotonic()
            loaded = await asyncio.to_thread(self._loader, self.options)
            actual = embedding_dimension(loaded.model)
            if actual != self.options.dimensions:
                raise EmbeddingProviderError(
                    "model_dimension_mismatch",
                    f"The model produces {actual} dimensions; "
                    f"EMBEDDING_DIMENSIONS is {self.options.dimensions}.",
                    retryable=False,
                )
            loaded.model.max_seq_length = self.options.max_seq_length
            self._loaded = loaded
            self.load_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "embedding.model_loaded",
                extra={
                    "model": self.options.model,
                    "revision": loaded.revision,
                    "device": loaded.device,
                    "load_ms": self.load_ms,
                },
            )

    def _require(self) -> LoadedModel:
        if self._loaded is None:
            raise EmbeddingProviderError(
                "model_not_loaded", "The embedding model is not loaded.", retryable=True
            )
        return self._loaded

    # --- Model description -----------------------------------------------------------------

    def get_model_info(self) -> EmbeddingModelInfo:
        loaded = self._loaded
        revision = loaded.revision if loaded else self.options.revision
        details = {"dtype": self.options.dtype, "max_seq_length": str(self.options.max_seq_length)}
        if loaded:
            details |= {"device": loaded.device, **loaded.details}
        return EmbeddingModelInfo(
            provider=PROVIDER,
            model=self.options.model,
            dimensions=self.options.dimensions,
            max_input_tokens=self.options.max_seq_length,
            # One call may hold many texts: memory is controlled per forward pass inside.
            max_batch_size=4096,
            max_batch_tokens=10_000_000,
            input_types=("document",),
            revision=revision,
            tokenizer=f"huggingface/{self.options.model}" + (f"@{revision}" if revision else ""),
            execution="local",
            details=details,
        )

    def get_dimensions(self) -> int:
        return self.options.dimensions

    def get_token_limit(self) -> int:
        return self.options.max_seq_length

    def get_supported_input_types(self) -> tuple[InputType, ...]:
        return ("document",)

    def count_tokens(self, texts: list[str]) -> list[int]:
        """Tokens the model sees per text (its own tokenizer, special tokens included, never
        truncated), so the input limit is checked exactly before inference."""
        tokenizer = self._require().model.tokenizer
        with self._model_lock:
            encoded = tokenizer(list(texts), add_special_tokens=True, truncation=False, verbose=False)
        return [len(ids) for ids in encoded["input_ids"]]

    # --- Inference -------------------------------------------------------------------------

    async def embed_documents(
        self, texts: list[str], *, input_type: InputType = "document"
    ) -> EmbeddingResult:
        if input_type != "document":
            raise EmbeddingProviderError(
                "input_type_unsupported", "Only documents are embedded.", retryable=False
            )
        await self.load()
        if not texts:
            return EmbeddingResult(vectors=[], model=self.options.model)
        lengths = self.count_tokens(texts)
        if max(lengths) > self.options.max_seq_length:  # the generator checks first; never truncate
            raise EmbeddingProviderError(
                "input_too_long", "A text exceeds EMBEDDING_MAX_SEQ_LENGTH.", retryable=False
            )
        cancel = threading.Event()
        try:
            vectors = await asyncio.to_thread(self._encode_all, list(texts), lengths, cancel)
        except asyncio.CancelledError:
            cancel.set()  # the thread stops after its current forward pass
            raise
        return EmbeddingResult(vectors=vectors, model=self.options.model, usage_tokens=sum(lengths))

    def _encode_all(self, texts: list[str], lengths: list[int], cancel: threading.Event) -> list[list[float]]:
        out: list[list[float] | None] = [None] * len(texts)
        with self._model_lock:
            for group in plan_forward_passes(lengths, self.options.batch_size, self.options.max_batch_tokens):
                for index, vector in zip(group, self._encode_group(texts, group, cancel), strict=True):
                    out[index] = vector
        return [v for v in out if v is not None]

    def _encode_group(self, texts: list[str], group: list[int], cancel: threading.Event) -> list[list[float]]:
        if cancel.is_set():
            raise _Cancelled
        model = self._require().model
        try:
            encoded = model.encode(
                [texts[i] for i in group],
                batch_size=len(group),
                show_progress_bar=False,
                convert_to_numpy=True,
                normalize_embeddings=True,
            )
        except Exception as exc:
            if not is_out_of_memory(exc):
                raise EmbeddingProviderError(
                    "inference_failed", f"Local inference failed ({type(exc).__name__}).", retryable=False
                ) from exc
            _release_memory()
            if len(group) == 1:
                raise EmbeddingProviderError(
                    "provider_out_of_memory",
                    "One text does not fit in memory; lower EMBEDDING_MAX_SEQ_LENGTH or use a larger device.",
                    retryable=False,
                ) from exc
            mid = len(group) // 2
            logger.warning("embedding.out_of_memory_split", extra={"texts": len(group)})
            return self._encode_group(texts, group[:mid], cancel) + self._encode_group(
                texts, group[mid:], cancel
            )
        return [[float(x) for x in row] for row in encoded]


def plan_forward_passes(lengths: Sequence[int], batch_size: int, max_batch_tokens: int) -> list[list[int]]:
    """Group text indices into forward passes: similar lengths together (less padding), at most
    ``batch_size`` texts and ``max_batch_tokens`` padded tokens (texts x longest) per pass."""
    order = sorted(range(len(lengths)), key=lambda i: lengths[i])
    groups: list[list[int]] = []
    current: list[int] = []
    longest = 0
    for index in order:
        size = max(longest, lengths[index])
        if current and (len(current) >= batch_size or size * (len(current) + 1) > max_batch_tokens):
            groups.append(current)
            current, size = [], lengths[index]
        current.append(index)
        longest = size
    if current:
        groups.append(current)
    return groups


def embedding_dimension(model: Any) -> int:
    getter = getattr(model, "get_embedding_dimension", None) or model.get_sentence_embedding_dimension
    return int(getter() or 0)


def is_out_of_memory(exc: BaseException) -> bool:
    return (
        isinstance(exc, MemoryError)
        or type(exc).__name__ == "OutOfMemoryError"
        or "out of memory" in str(exc).lower()
    )


def _release_memory() -> None:
    try:
        import torch
    except ImportError:  # test doubles run without torch
        return
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def resolve_device(requested: str, torch: Any) -> str:
    if requested != "auto":
        if requested.startswith("cuda") and not torch.cuda.is_available():
            raise EmbeddingProviderError(
                "device_unavailable", "EMBEDDING_DEVICE is cuda but no GPU is available.", retryable=False
            )
        if requested == "mps" and not torch.backends.mps.is_available():
            raise EmbeddingProviderError(
                "device_unavailable", "EMBEDDING_DEVICE is mps but it is not available.", retryable=False
            )
        return requested
    if torch.cuda.is_available():
        return "cuda"
    mps = getattr(getattr(torch, "backends", None), "mps", None)
    if mps is not None and mps.is_available():
        return "mps"
    return "cpu"


def download_model(options: LocalModelOptions, snapshot_download: Callable[..., str]) -> Path:
    """Fetch (or find in the cache) the model files; returns the local snapshot directory."""
    try:
        path = snapshot_download(
            repo_id=options.model,
            revision=options.revision,
            cache_dir=options.cache_dir,
            local_files_only=not options.allow_download,
            allow_patterns=list(_ALLOW_PATTERNS),
            ignore_patterns=list(_IGNORE_PATTERNS),
        )
    except Exception as exc:  # hub errors (offline, not found, network) differ between versions
        name = type(exc).__name__
        if not options.allow_download:
            raise EmbeddingProviderError(
                "model_not_cached",
                f"{options.model} is not in the local cache and downloads are disabled ({name}).",
                retryable=False,
            ) from exc
        if name in {"RepositoryNotFoundError", "RevisionNotFoundError", "GatedRepoError"}:
            raise EmbeddingProviderError(
                "model_not_found", f"{options.model} could not be found ({name}).", retryable=False
            ) from exc
        raise EmbeddingProviderError(
            "model_download_failed", f"{options.model} could not be downloaded ({name}).", retryable=True
        ) from exc
    return Path(path)


def load_sentence_transformer(options: LocalModelOptions) -> LoadedModel:
    """Default loader: download / find the snapshot, then load it with sentence-transformers."""
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")  # worker logs stay structured
    try:
        import torch
        import transformers
        from huggingface_hub import snapshot_download
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:
        raise EmbeddingProviderError(
            "provider_dependency_missing",
            "sentence-transformers and torch are not installed (requirements-embeddings-local.txt).",
            retryable=False,
        ) from exc
    transformers.utils.logging.disable_progress_bar()
    path = download_model(options, snapshot_download)
    device = resolve_device(options.device, torch)
    if options.cpu_threads:
        torch.set_num_threads(options.cpu_threads)
    if options.gpu_memory_fraction and device.startswith("cuda"):
        torch.cuda.set_per_process_memory_fraction(options.gpu_memory_fraction, torch.device(device))
    dtype = getattr(torch, options.dtype)
    try:
        model = SentenceTransformer(
            str(path),
            device=device,
            trust_remote_code=False,
            local_files_only=True,
            model_kwargs={"dtype": dtype},
        )
    except Exception as exc:
        if is_out_of_memory(exc):
            raise EmbeddingProviderError(
                "provider_out_of_memory", "The model does not fit in memory on this device.", retryable=False
            ) from exc
        raise EmbeddingProviderError(
            "model_load_failed", f"The model could not be loaded ({type(exc).__name__}).", retryable=False
        ) from exc
    model.eval()
    details = {"torch": torch.__version__, "threads": str(torch.get_num_threads())}
    return LoadedModel(model=model, revision=path.name, device=device, details=details)
