"""Stage 3.6 local Hugging Face provider (BAAI/bge-m3 through sentence-transformers).

The model is replaced by a small stand-in object: no download, no torch inference, no network.
The real model is exercised only by the opt-in test ``tests/integration/test_bge_m3_model.py``.
"""

import asyncio
import hashlib
import math
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Environment
from app.integrations.llm import create_embedding_provider
from app.integrations.llm.base import EmbeddingProviderError
from app.integrations.llm.huggingface_local import (
    HuggingFaceLocalEmbeddingProvider,
    LoadedModel,
    LocalModelOptions,
    download_model,
    plan_forward_passes,
    resolve_device,
)
from app.modules.chunking.config import ChunkingConfig, chunk_tokenizer
from app.modules.embeddings.generation import EmbeddingGenerator, EmbeddingInput, GenerationLimits, Usage
from tests.unit.test_config import make as make_settings

pytestmark = pytest.mark.anyio

DIMS = 8
REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
BGE = {
    "EMBEDDING_PROVIDER": "huggingface_local",
    "EMBEDDING_MODEL": "BAAI/bge-m3",
    "EMBEDDING_DIMENSIONS": 1024,
    # tests/conftest.py pins these two in the environment; the documented defaults are tested here
    "CHUNK_TOKENIZER": "auto",
    "EMBEDDING_ALLOW_DOWNLOAD": True,
}


class StandInTokenizer:
    """Whitespace tokens plus 2 special tokens, like <s> ... </s>."""

    def __call__(self, texts: list[str], **kwargs: Any) -> dict[str, list[list[int]]]:
        assert kwargs == {"add_special_tokens": True, "truncation": False, "verbose": False}
        return {"input_ids": [[0] * (len(t.split()) + 2) for t in texts]}


class StandInModel:
    def __init__(self, dims: int = DIMS, *, oom_above: int | None = None, fail: bool = False):
        self.dims = dims
        self.oom_above = oom_above
        self.fail = fail
        self.passes: list[list[str]] = []
        self.tokenizer = StandInTokenizer()
        self.max_seq_length = 8192
        self.gate: threading.Event | None = None

    def get_embedding_dimension(self) -> int:
        return self.dims

    def encode(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        assert kwargs["normalize_embeddings"] is True and kwargs["batch_size"] == len(texts)
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail:
            raise ValueError("broken weights")
        if self.oom_above is not None and len(texts) > self.oom_above:
            raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")
        self.passes.append(list(texts))
        return [vector(t, self.dims) for t in texts]


def vector(text: str, dims: int = DIMS) -> list[float]:
    digest = hashlib.sha256(text.encode()).digest()
    return [(b - 127.5) / 127.5 for b in digest[:dims]]


def provider(
    model: StandInModel | None = None, **options: Any
) -> tuple[HuggingFaceLocalEmbeddingProvider, list]:
    model = model or StandInModel()
    loads: list[LocalModelOptions] = []

    def loader(opts: LocalModelOptions) -> LoadedModel:
        loads.append(opts)
        return LoadedModel(model=model, revision=REVISION, device="cpu", details={"threads": "4"})

    values = {"model": "BAAI/bge-m3", "dimensions": DIMS} | options
    return HuggingFaceLocalEmbeddingProvider(LocalModelOptions(**values), loader=loader), loads


# --- loading -------------------------------------------------------------------------------------


async def test_building_the_provider_loads_nothing() -> None:
    hf, loads = provider()
    assert loads == []
    info = hf.get_model_info()
    assert (info.provider, info.model, info.revision, info.execution) == (
        "huggingface_local",
        "BAAI/bge-m3",
        None,
        "local",
    )
    assert info.tokenizer == "huggingface/BAAI/bge-m3"
    with pytest.raises(EmbeddingProviderError) as error:
        hf.count_tokens(["text"])
    assert error.value.code == "model_not_loaded"


def test_the_factory_builds_without_importing_or_downloading_anything() -> None:
    built = create_embedding_provider(make_settings(**BGE, EMBEDDING_MODEL_REVISION=REVISION))
    assert isinstance(built, HuggingFaceLocalEmbeddingProvider)
    assert built._loaded is None  # loaded lazily by the embedding worker only
    options = built.options
    assert (options.model, options.dimensions, options.revision, options.device) == (
        "BAAI/bge-m3",
        1024,
        REVISION,
        "auto",
    )
    assert (options.batch_size, options.max_batch_tokens, options.max_seq_length) == (8, 8192, 1024)
    assert options.allow_download is True and options.dtype == "float32"


async def test_load_happens_once_and_reports_the_exact_weights() -> None:
    hf, loads = provider(max_seq_length=512)
    await asyncio.gather(hf.load(), hf.load(), hf.load())
    await hf.load()
    assert len(loads) == 1
    info = hf.get_model_info()
    assert info.revision == REVISION and info.tokenizer == f"huggingface/BAAI/bge-m3@{REVISION}"
    assert info.details["device"] == "cpu" and info.details["max_seq_length"] == "512"
    assert info.max_input_tokens == 512 and hf._loaded is not None
    assert hf._loaded.model.max_seq_length == 512  # applied to the model
    assert hf.count_tokens(["one two three", ""]) == [5, 2]  # the model's own tokenizer


async def test_a_dimension_mismatch_is_permanent_and_leaves_the_model_unloaded() -> None:
    hf, loads = provider(StandInModel(dims=768))
    for _ in range(2):
        with pytest.raises(EmbeddingProviderError) as error:
            await hf.load()
        assert error.value.code == "model_dimension_mismatch" and not error.value.retryable
    assert len(loads) == 2 and hf._loaded is None


# --- inference -----------------------------------------------------------------------------------


def test_forward_passes_respect_text_and_padded_token_limits() -> None:
    assert plan_forward_passes([], 8, 100) == []
    assert plan_forward_passes([5, 5, 5, 5, 5], 2, 1000) == [[0, 1], [2, 3], [4]]
    # padded tokens = texts x longest: 10x3 = 30 fits 30, a 4th would need 40
    assert plan_forward_passes([10, 10, 10, 10], 8, 30) == [[0, 1, 2], [3]]
    # sorted by length (less padding); a long text never shares a pass that would overflow
    assert plan_forward_passes([50, 5, 6, 40], 8, 60) == [[1, 2], [3], [0]]
    assert plan_forward_passes([100], 8, 60) == [[0]]  # one text always gets its own pass


async def test_embedding_returns_vectors_in_input_order_across_forward_passes() -> None:
    model = StandInModel()
    hf, _ = provider(model, batch_size=2, max_batch_tokens=1000)
    texts = ["a b c d e", "a", "a b", "a b c", "word"]
    result = await hf.embed_documents(texts)
    assert result.vectors == [vector(t) for t in texts]
    assert result.model == "BAAI/bge-m3" and result.usage_tokens == sum(len(t.split()) + 2 for t in texts)
    assert [len(p) for p in model.passes] == [2, 2, 1]
    assert await hf.embed_documents([]) == type(result)(vectors=[], model="BAAI/bge-m3")


async def test_out_of_memory_passes_are_retried_in_halves() -> None:
    model = StandInModel(oom_above=1)
    hf, _ = provider(model, batch_size=4)
    texts = ["one", "two", "three", "four"]
    assert (await hf.embed_documents(texts)).vectors == [vector(t) for t in texts]
    assert all(len(p) == 1 for p in model.passes)


async def test_a_single_text_that_does_not_fit_fails_permanently() -> None:
    hf, _ = provider(StandInModel(oom_above=0))
    with pytest.raises(EmbeddingProviderError) as error:
        await hf.embed_documents(["too big"])
    assert error.value.code == "provider_out_of_memory" and not error.value.retryable


async def test_other_inference_errors_are_permanent_and_carry_no_content() -> None:
    hf, _ = provider(StandInModel(fail=True))
    with pytest.raises(EmbeddingProviderError) as error:
        await hf.embed_documents(["secret document text"])
    assert error.value.code == "inference_failed" and "secret" not in error.value.message


async def test_inputs_longer_than_the_limit_are_refused_never_truncated() -> None:
    model = StandInModel()
    hf, _ = provider(model, max_seq_length=16)
    with pytest.raises(EmbeddingProviderError) as error:
        await hf.embed_documents(["word " * 15])  # 17 tokens with specials
    assert error.value.code == "input_too_long" and model.passes == []
    with pytest.raises(EmbeddingProviderError):
        await hf.embed_documents(["query"], input_type="query")


async def test_cancellation_stops_after_the_current_forward_pass() -> None:
    model = StandInModel()
    model.gate = threading.Event()
    hf, _ = provider(model, batch_size=1)
    task = asyncio.ensure_future(hf.embed_documents(["one", "two", "three"]))
    await asyncio.sleep(0.05)  # the first pass is waiting inside the thread
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    model.gate.set()
    await asyncio.sleep(0.1)
    assert len(model.passes) == 1  # the remaining passes never ran
    model.gate = None
    assert len((await hf.embed_documents(["four"])).vectors) == 1  # the model is usable again


async def test_vectors_pass_through_the_generator_normalised_and_validated() -> None:
    hf, _ = provider(batch_size=3)
    await hf.load()
    gen = EmbeddingGenerator(hf, GenerationLimits())
    texts = ["alpha beta", "gamma", "delta epsilon zeta"]
    tokens = hf.count_tokens(texts)
    usage = Usage()
    vectors = await gen.embed(
        [EmbeddingInput(i, t, n) for i, (t, n) in enumerate(zip(texts, tokens, strict=True))], usage
    )
    assert all(len(v) == DIMS and math.isclose(math.fsum(x * x for x in v), 1.0) for v in vectors.values())
    assert usage.provider_tokens == sum(tokens) and usage.provider_models == {"BAAI/bge-m3"}


# --- device and download ---------------------------------------------------------------------------


def fake_torch(cuda: bool = False, mps: bool = False) -> Any:
    return SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: cuda),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: mps)),
    )


def test_device_resolution() -> None:
    assert resolve_device("auto", fake_torch()) == "cpu"
    assert resolve_device("auto", fake_torch(cuda=True)) == "cuda"
    assert resolve_device("auto", fake_torch(mps=True)) == "mps"
    assert resolve_device("cpu", fake_torch(cuda=True)) == "cpu"
    assert resolve_device("cuda:1", fake_torch(cuda=True)) == "cuda:1"
    for requested in ("cuda", "mps"):
        with pytest.raises(EmbeddingProviderError) as error:
            resolve_device(requested, fake_torch())
        assert error.value.code == "device_unavailable" and not error.value.retryable


def test_download_fetches_only_the_dense_model_files() -> None:
    calls: list[dict[str, Any]] = []

    def snapshot_download(**kwargs: Any) -> str:
        calls.append(kwargs)
        return f"/cache/models--BAAI--bge-m3/snapshots/{REVISION}"

    options = LocalModelOptions(model="BAAI/bge-m3", dimensions=1024, revision=REVISION, cache_dir="/cache")
    path = download_model(options, snapshot_download)
    assert path.name == REVISION
    (call,) = calls
    assert call["repo_id"] == "BAAI/bge-m3" and call["revision"] == REVISION and call["cache_dir"] == "/cache"
    assert call["local_files_only"] is False
    assert "pytorch_model.bin" in call["allow_patterns"] and "1_Pooling/*" in call["allow_patterns"]
    assert {"onnx/*", "colbert_linear.pt", "sparse_linear.pt"} <= set(call["ignore_patterns"])
    download_model(LocalModelOptions(model="m/x", dimensions=8, allow_download=False), snapshot_download)
    assert calls[-1]["local_files_only"] is True  # offline: cache only


@pytest.mark.parametrize(
    ("error_name", "allow_download", "code", "retryable"),
    [
        ("LocalEntryNotFoundError", False, "model_not_cached", False),
        ("RepositoryNotFoundError", True, "model_not_found", False),
        ("RevisionNotFoundError", True, "model_not_found", False),
        ("ConnectionError", True, "model_download_failed", True),
    ],
)
def test_download_errors_are_classified(
    error_name: str, allow_download: bool, code: str, retryable: bool
) -> None:
    error_type = type(error_name, (Exception,), {})

    def snapshot_download(**kwargs: Any) -> str:
        raise error_type("hub said no")

    options = LocalModelOptions(model="BAAI/bge-m3", dimensions=1024, allow_download=allow_download)
    with pytest.raises(EmbeddingProviderError) as error:
        download_model(options, snapshot_download)
    assert (error.value.code, error.value.retryable) == (code, retryable)


# --- settings and chunk tokenizer ------------------------------------------------------------------


@pytest.mark.parametrize(
    "values",
    [
        {"EMBEDDING_PROVIDER": "huggingface_local"},  # no model / dimensions
        {**BGE, "EMBEDDING_DIMENSIONS": None},
        {**BGE, "EMBEDDING_DEVICE": "gpu"},
        {**BGE, "EMBEDDING_DEVICE": "cpu", "EMBEDDING_DTYPE": "float16"},
        {**BGE, "EMBEDDING_MAX_SEQ_LENGTH": 600},  # not above CHUNK_MAX_TOKENS (700)
        {**BGE, "EMBEDDING_LOCAL_MAX_BATCH_TOKENS": 512},  # below EMBEDDING_MAX_SEQ_LENGTH
        {**BGE, "EMBEDDING_MODEL": "../../etc/passwd"},
        {**BGE, "EMBEDDING_MODEL_REVISION": "main; rm -rf /"},
        {**BGE, "CHUNK_TOKENIZER": "huggingface/../x"},
    ],
)
def test_invalid_local_model_settings_are_refused(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_settings(**values)


def test_production_requires_a_pinned_revision() -> None:
    production = {"APP_ENV": Environment.PRODUCTION, "QDRANT_API_KEY": "q" * 32, **BGE}
    with pytest.raises(ValidationError, match="EMBEDDING_MODEL_REVISION"):
        make_settings(**production)
    assert make_settings(**production, EMBEDDING_MODEL_REVISION=REVISION).EMBEDDING_MODEL == "BAAI/bge-m3"


def test_documented_configuration_is_valid_and_needs_no_key() -> None:
    settings = make_settings(**BGE, EMBEDDING_DEVICE="auto", EMBEDDING_API_KEY="")
    assert settings.EMBEDDING_API_KEY is None and settings.EMBEDDING_DEVICE == "auto"


def test_chunk_sizes_follow_the_embedding_models_tokenizer_by_default() -> None:
    auto = {"CHUNK_TOKENIZER": "auto"}
    assert chunk_tokenizer(make_settings(**auto)) == "tiktoken/cl100k_base"
    assert chunk_tokenizer(make_settings(**auto, EMBEDDING_PROVIDER="fake")) == "tiktoken/cl100k_base"
    assert chunk_tokenizer(make_settings(**BGE)) == "huggingface/BAAI/bge-m3"
    pinned = make_settings(**BGE, EMBEDDING_MODEL_REVISION=REVISION)
    assert chunk_tokenizer(pinned) == f"huggingface/BAAI/bge-m3@{REVISION}"
    assert (
        chunk_tokenizer(make_settings(**(BGE | {"CHUNK_TOKENIZER": "tiktoken/cl100k_base"})))
        == "tiktoken/cl100k_base"
    )
    bge = ChunkingConfig.from_settings(pinned)
    assert bge.tokenizer == f"huggingface/BAAI/bge-m3@{REVISION}" == bge.snapshot()["tokenizer"]
    assert bge.config_hash != ChunkingConfig().config_hash  # another tokenizer is another configuration
