"""Opt-in check of the real BAAI/bge-m3 model (downloads ~2.3 GB on the first run).

Skipped unless ``RUN_MODEL_TESTS=1``. Needs ``requirements-embeddings-local.txt``. The only
network access is the Hugging Face Hub download of public model files into the local cache;
no document text leaves the machine. Optional: ``EMBEDDING_CACHE_DIR`` to choose the cache,
``MODEL_TEST_OFFLINE=1`` to load from the cache only (no network).

    RUN_MODEL_TESTS=1 pytest tests/integration/test_bge_m3_model.py -s
"""

import math
import os
import time

import pytest

from app.integrations.llm import create_embedding_provider
from app.integrations.llm.huggingface_local import HuggingFaceLocalEmbeddingProvider
from app.modules.chunking.tokenizer import load_tokenizer
from app.modules.embeddings.vectors import validate_vectors
from tests.unit.test_config import make as make_settings

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.environ.get("RUN_MODEL_TESTS") != "1", reason="set RUN_MODEL_TESTS=1 (downloads bge-m3)"
    ),
]

REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
TEXTS = [
    "Guide > Booking\n\nBook a coaching session with your coach through the client portal.",
    "Guide > Booking\n\nSchedule an appointment with a coach online.",
    "Invoices > Tax\n\nThe quarterly sales tax return is filed with the revenue agency.",
    "Guide > Réservation\n\nRéservez une séance de coaching avec votre coach en ligne.",
]


def cosine(a: list[float], b: list[float]) -> float:
    return math.fsum(x * y for x, y in zip(a, b, strict=True))


async def test_bge_m3_dense_embeddings_on_this_machine() -> None:
    settings = make_settings(
        EMBEDDING_PROVIDER="huggingface_local",
        EMBEDDING_MODEL="BAAI/bge-m3",
        EMBEDDING_DIMENSIONS=1024,
        EMBEDDING_MODEL_REVISION=REVISION,
        EMBEDDING_DEVICE="auto",
        # tests/conftest.py makes every other test offline; MODEL_TEST_OFFLINE=1 checks the cache-only path
        EMBEDDING_ALLOW_DOWNLOAD=os.environ.get("MODEL_TEST_OFFLINE") != "1",
        EMBEDDING_CACHE_DIR=os.environ.get("EMBEDDING_CACHE_DIR") or None,
    )
    provider = create_embedding_provider(settings)
    assert isinstance(provider, HuggingFaceLocalEmbeddingProvider)

    started = time.monotonic()
    await provider.load()
    load_s = time.monotonic() - started
    info = provider.get_model_info()
    assert info.revision == REVISION and info.dimensions == 1024 and info.execution == "local"

    counts = provider.count_tokens(TEXTS)
    chunk_tokenizer = load_tokenizer(
        f"huggingface/BAAI/bge-m3@{REVISION}", cache_dir=settings.EMBEDDING_CACHE_DIR
    )
    assert counts == [chunk_tokenizer.count(t) + 2 for t in TEXTS]  # same tokenizer, plus <s> </s>

    started = time.monotonic()
    result = await provider.embed_documents(TEXTS)
    embed_s = time.monotonic() - started
    vectors = validate_vectors(result.vectors, expected_count=len(TEXTS), dimensions=1024)
    assert all(math.isclose(math.fsum(v * v for v in vec), 1.0, abs_tol=1e-4) for vec in vectors)
    booking, schedule, tax, french = vectors
    assert cosine(booking, schedule) > cosine(booking, tax) + 0.1
    assert cosine(booking, french) > cosine(booking, tax) + 0.1  # multilingual
    again = await provider.embed_documents(TEXTS[:1])
    assert cosine(again.vectors[0], booking) > 0.9999  # deterministic on the same device

    print(
        f"\nbge-m3 on {info.details.get('device')} ({info.details.get('threads')} threads): "
        f"load {load_s:.1f}s, {len(TEXTS)} texts / {sum(counts)} tokens in {embed_s:.2f}s; "
        f"cos(booking, schedule)={cosine(booking, schedule):.3f}, "
        f"cos(booking, tax)={cosine(booking, tax):.3f}, "
        f"cos(booking, french)={cosine(booking, french):.3f}"
    )
