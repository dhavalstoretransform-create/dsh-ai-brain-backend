"""Stage 3.8.4 retrieval search: pure parts (no database, no Qdrant, no model)."""

import math
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.integrations.llm.base import EmbeddingModelInfo
from app.integrations.qdrant.index import QdrantVectorIndex
from app.integrations.query_embedding import QueryEmbedding
from app.modules.embeddings.vectors import space_key_for
from app.modules.embeddings.worker import space_key
from app.modules.indexing.points import point_id
from app.modules.knowledge.models import KnowledgeChunk
from app.modules.retrieval.search import (
    Narrowing,
    _heading_path,
    candidate_limit,
    embedding_space,
    parse_candidates,
)
from app.modules.vector_store.base import SearchHit, VectorStoreError

SPACE = "huggingface_local:baai/bge-m3:5617a9f61b02:1024:in1"
REVISION = "5617a9f61b028005a4858fdac845db406aefb181"


def payload(chunk_id: uuid.UUID, **override: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "payload_version": 1,
        "space_key": SPACE,
        "chunk_id": str(chunk_id),
        "document_id": str(uuid.uuid4()),
        "version_id": str(uuid.uuid4()),
        "chunking_run_id": str(uuid.uuid4()),
        "embedding_run_id": str(uuid.uuid4()),
    }
    return values | override


def hit(score: float, chunk_id: uuid.UUID | None = None, **override: Any) -> SearchHit:
    chunk_id = chunk_id or uuid.uuid4()
    point = override.pop("point", None)
    return SearchHit(
        id=point or point_id(SPACE, chunk_id), score=score, payload=payload(chunk_id, **override)
    )


def settings(**overrides: Any) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        SECRET_KEY="unit-test-secret-key-that-is-long-enough-012345",
        DATABASE_URL="postgresql+asyncpg://u:p@127.0.0.1:5433/x_test",
        QDRANT_URL="http://127.0.0.1:6333",
        **overrides,
    )


# --- Space keys ---------------------------------------------------------------------------------------


def test_the_api_derives_the_same_space_key_as_the_embedding_worker() -> None:
    info = EmbeddingModelInfo(
        provider="huggingface_local",
        model="BAAI/bge-m3",
        dimensions=1024,
        max_input_tokens=8192,
        max_batch_size=8,
        max_batch_tokens=8192,
        input_types=("document", "query"),
        tokenizer="huggingface/BAAI/bge-m3",
        execution="local",
        revision=REVISION,
    )
    assert (
        space_key(info, "1")
        == space_key_for("huggingface_local", "BAAI/bge-m3", REVISION, 1024, "1")
        == SPACE
    )
    embedding = QueryEmbedding(
        vector=[0.0] * 1024,
        provider="huggingface_local",
        model="BAAI/bge-m3",
        model_revision=REVISION,
        dimension=1024,
        query_chars=5,
        query_tokens=3,
        latency_ms=1.0,
    )
    assert embedding_space(embedding) == SPACE


@pytest.mark.parametrize(
    "change",
    [{"provider": "fake"}, {"model": "BAAI/bge-small"}, {"model_revision": None}, {"dimension": 768}],
)
def test_any_identity_change_is_another_space(change: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "vector": [],
        "provider": "huggingface_local",
        "model": "BAAI/bge-m3",
        "model_revision": REVISION,
        "dimension": 1024,
        "query_chars": 1,
        "query_tokens": None,
        "latency_ms": 0.0,
    }
    assert embedding_space(QueryEmbedding(**(base | change))) != SPACE


# --- Candidates ---------------------------------------------------------------------------------------


def test_candidates_keep_similarity_order_and_break_ties_by_point_id() -> None:
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hits = [hit(0.5, a), hit(0.9, b), hit(0.5, c)]
    kept, dropped = parse_candidates(hits, SPACE)
    tied = sorted([a, c], key=lambda x: point_id(SPACE, x))
    assert [k.chunk_id for k in kept] == [b, *tied] and dropped == 0
    assert kept[0].score == 0.9


@pytest.mark.parametrize(
    "bad",
    [
        {"payload_version": 2},
        {"payload_version": "1"},
        {"space_key": "fake:other:4:in1"},
        {"chunk_id": "not-a-uuid"},
        {"document_id": None},
        {"embedding_run_id": "x"},
        {"point": str(uuid.uuid4())},
    ],
)
def test_inconsistent_hits_are_dropped(bad: dict[str, Any]) -> None:
    good = hit(0.4)
    kept, dropped = parse_candidates([hit(0.9, **bad), good], SPACE)
    assert [k.chunk_id for k in kept] == [uuid.UUID(good.payload["chunk_id"])] and dropped == 1


def test_a_hit_without_any_payload_is_dropped() -> None:
    chunk_id = uuid.uuid4()
    kept, dropped = parse_candidates([SearchHit(id=point_id(SPACE, chunk_id), score=0.9, payload={})], SPACE)
    assert (kept, dropped) == ([], 1)


@pytest.mark.parametrize("score", [math.nan, math.inf, -math.inf])
def test_non_finite_scores_are_dropped(score: float) -> None:
    kept, dropped = parse_candidates([hit(score), hit(0.1)], SPACE)
    assert len(kept) == 1 and dropped == 1


def test_duplicates_are_kept_once() -> None:
    chunk_id = uuid.uuid4()
    kept, dropped = parse_candidates([hit(0.9, chunk_id), hit(0.9, chunk_id)], SPACE)
    assert [k.chunk_id for k in kept] == [chunk_id] and dropped == 1


def test_a_point_of_another_space_with_a_matching_payload_is_dropped() -> None:
    """The id must be the chunk's point id in *this* space, not merely any id."""
    chunk_id = uuid.uuid4()
    foreign = SearchHit(id=point_id("fake:other:4:in1", chunk_id), score=0.9, payload=payload(chunk_id))
    assert parse_candidates([foreign], SPACE) == ([], 1)


def test_payload_values_are_kept_as_canonical_strings() -> None:
    chunk_id, document_id = uuid.uuid4(), uuid.uuid4()
    (candidate,), _ = parse_candidates([hit(0.9, chunk_id, document_id=str(document_id).upper())], SPACE)
    assert candidate.payload["document_id"] == str(document_id)
    assert set(candidate.payload) == {"document_id", "version_id", "chunking_run_id", "embedding_run_id"}


# --- Over-fetching and narrowing ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "multiplier", "cap", "expected"),
    [(5, 4, 80, 20), (10, 4, 80, 40), (10, 20, 80, 80), (10, 1, 80, 10), (10, 4, 10, 10)],
)
def test_candidate_limit_is_bounded(limit: int, multiplier: int, cap: int, expected: int) -> None:
    s = settings(
        RETRIEVAL_CANDIDATE_MULTIPLIER=multiplier, RETRIEVAL_MAX_CANDIDATES=cap, RETRIEVAL_MAX_LIMIT=10
    )
    assert candidate_limit(limit, s) == expected


def test_narrowing_only_applies_when_small_enough() -> None:
    narrowing = Narrowing(("s1",), ("d1", "d2"), applied=True)
    assert narrowing.any_of() == {"source_id": ["s1"], "document_id": ["d1", "d2"]}
    assert Narrowing(("s1",), (), applied=False).any_of() is None
    assert Narrowing((), (), applied=False).nothing_retrievable
    assert not Narrowing(("s1",), (), applied=False).nothing_retrievable


# --- Settings -------------------------------------------------------------------------------------------


def test_retrieval_settings_defaults() -> None:
    s = settings()
    assert (s.RETRIEVAL_DEFAULT_LIMIT, s.RETRIEVAL_MAX_LIMIT) == (5, 10)
    assert (s.RETRIEVAL_CANDIDATE_MULTIPLIER, s.RETRIEVAL_MAX_CANDIDATES) == (4, 80)
    assert s.RETRIEVAL_QDRANT_TIMEOUT_SECONDS == 5


@pytest.mark.parametrize(
    "bad",
    [
        {"RETRIEVAL_MAX_LIMIT": 21},  # more than one audit row can record
        {"RETRIEVAL_DEFAULT_LIMIT": 8, "RETRIEVAL_MAX_LIMIT": 5},
        {"RETRIEVAL_MAX_CANDIDATES": 5, "RETRIEVAL_MAX_LIMIT": 10},
        {"RETRIEVAL_MAX_CANDIDATES": 501},
        {"RETRIEVAL_QDRANT_TIMEOUT_SECONDS": 0},
    ],
)
def test_unsafe_retrieval_settings_are_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        settings(**bad)


# --- Response fields --------------------------------------------------------------------------------


def test_heading_path_comes_from_the_chunk_and_is_bounded() -> None:
    chunk = KnowledgeChunk(metadata_={"heading_path": [f"h{i}" * 150 for i in range(15)]})
    path = _heading_path(chunk)
    assert len(path) == 10 and all(len(h) <= 200 for h in path)
    assert _heading_path(KnowledgeChunk(metadata_={"heading_path": "not a list"})) == []
    assert _heading_path(KnowledgeChunk(metadata_={})) == []


# --- Qdrant adapter ----------------------------------------------------------------------------------


class FakeClient:
    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.kwargs: dict[str, Any] = {}
        self.result = result
        self.error = error

    async def query_points(self, name: str, **kwargs: Any) -> Any:
        self.kwargs = {"name": name, **kwargs}
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.anyio
async def test_search_sends_a_bounded_query_with_an_optional_filter() -> None:
    point = SimpleNamespace(id=uuid.UUID(int=7), score=0.75, payload={"chunk_id": "c"})
    client = FakeClient(result=SimpleNamespace(points=[point]))
    index = QdrantVectorIndex(client, timeout_seconds=3)  # type: ignore[arg-type]
    hits = await index.search("col", [0.5, 0.5], limit=12, any_of={"source_id": ["s"], "document_id": []})
    assert hits == [SearchHit(id=str(uuid.UUID(int=7)), score=0.75, payload={"chunk_id": "c"})]
    kwargs = client.kwargs
    assert (kwargs["name"], kwargs["query"], kwargs["limit"], kwargs["timeout"]) == ("col", [0.5, 0.5], 12, 3)
    assert kwargs["with_vectors"] is False and kwargs["with_payload"] is True
    (condition,) = kwargs["query_filter"].should  # empty value lists add no condition
    assert (condition.key, condition.match.any) == ("source_id", ["s"])

    await index.search("col", [1.0], limit=1)
    assert client.kwargs["query_filter"] is None


@pytest.mark.anyio
async def test_search_failures_become_vector_store_errors() -> None:
    index = QdrantVectorIndex(FakeClient(error=TimeoutError()), timeout_seconds=1)  # type: ignore[arg-type]
    with pytest.raises(VectorStoreError) as caught:
        await index.search("col", [1.0], limit=1)
    assert caught.value.code == "qdrant_timeout" and caught.value.retryable
