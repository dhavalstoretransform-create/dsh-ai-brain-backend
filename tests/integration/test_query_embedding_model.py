"""Opt-in: the query embedding service with the real BAAI/bge-m3 model (Stage 3.8.3).

Skipped unless ``RUN_MODEL_TESTS=1``. Needs ``requirements-embeddings-local.txt`` and the model
in the local Hugging Face cache (downloads ~2.3 GB once unless ``MODEL_TEST_OFFLINE=1``). No text
leaves the machine.

    RUN_MODEL_TESTS=1 MODEL_TEST_OFFLINE=1 pytest tests/integration/test_query_embedding_model.py -s

Checks the pinned revision, 1024 finite unit-length values, repeatability, that a query vector is
the document-path vector of the same text (Stage 3.6 compatibility), retrieval sanity against
document-style inputs, and prints measured latencies.
"""

import math
import os
import statistics
import time

import pytest
from fastapi.testclient import TestClient

from app.modules.query_embedding.service import create_query_embedding_app
from tests.unit.test_config import make as make_settings

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.environ.get("RUN_MODEL_TESTS") != "1", reason="set RUN_MODEL_TESTS=1 (loads bge-m3)"
    ),
]

REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
TOKEN = "model-test-service-token-0123456789-abcdefghij"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
EMBED = "/internal/v1/embeddings/query"
QUERIES = {
    "short": "How do I book a coaching session?",
    "medium": (
        "I am a new client and I would like to understand how to book my first coaching session, "
        "what happens if I need to cancel it, and whether there is any fee for late changes."
    ),
    "long": " ".join(["Please explain the refund policy for premium members in detail."] * 25),
}
DOCUMENTS = {  # document-style inputs (heading path + chunk), as Stage 3.6 embeds them
    "booking": "Guide > Booking\n\nBook a coaching session with your coach through the client portal.",
    "tax": "Invoices > Tax\n\nThe quarterly sales tax return is filed with the revenue agency.",
}


def cosine(a: list[float], b: list[float]) -> float:
    return math.fsum(x * y for x, y in zip(a, b, strict=True))


def test_query_embeddings_with_bge_m3() -> None:
    settings = make_settings(
        EMBEDDING_PROVIDER="huggingface_local",
        EMBEDDING_MODEL="BAAI/bge-m3",
        EMBEDDING_DIMENSIONS=1024,
        EMBEDDING_MODEL_REVISION=REVISION,
        EMBEDDING_DEVICE="auto",
        EMBEDDING_ALLOW_DOWNLOAD=os.environ.get("MODEL_TEST_OFFLINE") != "1",
        EMBEDDING_CACHE_DIR=os.environ.get("EMBEDDING_CACHE_DIR") or None,
        QUERY_EMBEDDING_SERVICE_TOKEN=TOKEN,
        QUERY_EMBEDDING_TIMEOUT_SECONDS=60,
    )
    app = create_query_embedding_app(settings)
    started = time.monotonic()
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        while client.get("/internal/v1/ready", headers=AUTH).json()["status"] == "loading":
            assert time.monotonic() - started < 600, "model did not load in 10 minutes"
            time.sleep(0.25)
        ready_s = time.monotonic() - started
        model = client.get("/internal/v1/model", headers=AUTH).json()
        assert model["status"] == "ready", model
        assert (model["model"], model["model_revision"], model["dimension"]) == (
            "BAAI/bge-m3",
            REVISION,
            1024,
        )

        body = client.post(EMBED, json={"query": QUERIES["short"]}, headers=AUTH).json()
        vector = body["embedding"]
        assert body["model_revision"] == REVISION and body["dimension"] == 1024 == len(vector)
        assert all(math.isfinite(v) for v in vector)
        assert math.isclose(math.sqrt(math.fsum(v * v for v in vector)), 1.0, abs_tol=1e-6)

        again = client.post(EMBED, json={"query": QUERIES["short"]}, headers=AUTH).json()["embedding"]
        assert cosine(vector, again) > 0.99999  # repeatable on the same device

        # Stage 3.6 compatibility: the document path of the same provider gives the same vector.
        provider = app.state.query_embedding.provider
        document_path = client.portal.call(provider.embed_documents, [QUERIES["short"]]).vectors[0]  # type: ignore[union-attr]
        assert cosine(vector, document_path) > 0.99999

        docs = {
            name: client.portal.call(provider.embed_documents, [text]).vectors[0]  # type: ignore[union-attr]
            for name, text in DOCUMENTS.items()
        }
        assert cosine(vector, docs["booking"]) > cosine(vector, docs["tax"]) + 0.1

        timings: dict[str, list[float]] = {}
        tokens: dict[str, int] = {}
        for label, query in QUERIES.items():
            for _ in range(10):
                t0 = time.perf_counter()
                result = client.post(EMBED, json={"query": query}, headers=AUTH).json()
                timings.setdefault(label, []).append((time.perf_counter() - t0) * 1000)
                tokens[label] = result["query_tokens"]

    print(
        f"\nmodel ready in {ready_s:.1f} s on {model['device']} ({model['dtype']}), "
        f"load_ms={model['load_ms']}"
    )
    for label, values in timings.items():
        values.sort()
        p95 = values[min(len(values) - 1, math.ceil(0.95 * len(values)) - 1)]
        print(
            f"{label:>6}: {tokens[label]:>4} tokens  median {statistics.median(values):7.1f} ms  "
            f"p95 {p95:7.1f} ms  max {values[-1]:7.1f} ms  (n={len(values)})"
        )
