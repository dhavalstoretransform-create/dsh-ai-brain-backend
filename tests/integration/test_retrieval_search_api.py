"""Stage 3.8.4 retrieval search over HTTP (local *_test database only).

Real Stage 2 login, real Stage 3.8.2 authorisation, audit and access rules in PostgreSQL. The
query embedding service is the real Stage 3.8.3 client over a mocked transport, and Qdrant is a
scripted in-memory index: each test decides which hits Qdrant "returns", so every rejection path
can be exercised. The real Qdrant and the real service are used in test_retrieval_pipeline.py.

Agents, sources, documents, collections and role mappings are created by each test on a freshly
emptied database; nothing is seeded and no real agent is touched.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import math
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.knowledge_retrieval import get_query_embedder, get_retrieval_index
from app.integrations.query_embedding import QueryEmbeddingClient
from app.modules.embeddings.vectors import space_key_for
from app.modules.indexing.collections import metadata_for
from app.modules.indexing.models import KnowledgeIndexingRun, KnowledgeVectorCollection
from app.modules.indexing.points import point_id
from app.modules.knowledge import service as knowledge_service
from app.modules.knowledge.constants import AccessLevel
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeAgentAccess,
    KnowledgeAgentRole,
    KnowledgeChunk,
    KnowledgeDocument,
)
from app.modules.retrieval import search as search_module
from app.modules.users.models import Role
from app.modules.vector_store.base import CollectionInfo, SearchHit, VectorStoreError
from tests.helpers import ApiHelper
from tests.integration.kms_fixtures import (
    active_version,
    add_chunks,
    approved_version,
    make_actor,
    make_agent,
    make_chunking_run,
    make_document,
    make_source,
)

pytestmark = pytest.mark.postgres

HMAC_KEY = "retrieval-test-hmac-key-0123456789abcdef"
SERVICE_TOKEN = "retrieval-test-service-token-0123456789abcdef"
MODEL = "retrieval-fixture"
DIMS = 4
SPACE = space_key_for("fake", MODEL, None, DIMS, "1")
QUERY = "  How do I   book a\tcoaching session?  "
NORMALIZED = "How do I book a coaching session?"
UNIT = [0.5, 0.5, 0.5, 0.5]


# --- Fakes -----------------------------------------------------------------------------------------


class FakeEmbeddingService:
    """The Stage 3.8.3 service's HTTP contract; ``mode`` scripts failures."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.queries: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {SERVICE_TOKEN}"
        text_ = json.loads(request.content)["query"]
        self.queries.append(text_)
        if self.mode == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if self.mode == "down":
            raise httpx.ConnectError("refused", request=request)
        if self.mode == "busy":
            return httpx.Response(429, json={"error": {"code": "service_busy", "message": "busy"}})
        vector: list[Any] = list(UNIT)
        dimension, model = DIMS, MODEL
        if self.mode == "nan":
            vector[0] = math.nan
        elif self.mode == "inf":
            vector[0] = math.inf
        elif self.mode == "wrong_dimension":
            vector, dimension = [0.6, 0.8], 2
        elif self.mode == "short_vector":
            vector = [0.6, 0.8]
        elif self.mode == "not_normalized":
            vector = [1.0, 1.0, 1.0, 1.0]
        elif self.mode == "other_model":
            model = "another-model"
        body = {
            "embedding": vector,
            "dimension": dimension,
            "provider": "fake",
            "model": model,
            "model_revision": None,
            "normalized": True,
            "normalization": "l2",
            "query_normalizer_version": "1",
            "query_chars": len(text_),
            "query_tokens": 8,
            "latency_ms": 1.0,
        }
        return httpx.Response(
            200, content=json.dumps(body, allow_nan=True), headers={"content-type": "application/json"}
        )


class FakeIndex:
    """A scripted ``VectorIndex``: ``hits`` is what Qdrant "returns"; every call is recorded."""

    def __init__(self) -> None:
        self.hits: list[SearchHit] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.metadata: dict[str, Any] = {}
        self.info_override: Any = "default"
        self.search_error: BaseException | None = None
        self.delay = 0.0

    async def get_collection(self, name: str) -> CollectionInfo | None:
        self.calls.append(("get_collection", {"name": name}))
        if self.info_override != "default":
            return self.info_override
        return CollectionInfo(
            name=name,
            dimensions=DIMS,
            distance="cosine",
            metadata=self.metadata,
            points_count=len(self.hits),
            indexed_vectors_count=len(self.hits),
            status="green",
        )

    async def search(self, name: str, vector: Any, *, limit: int, any_of: Any = None) -> list[SearchHit]:
        self.calls.append(
            ("search", {"name": name, "vector": list(vector), "limit": limit, "any_of": any_of})
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.search_error is not None:
            raise self.search_error
        return list(self.hits)[:limit]

    def searched(self) -> list[dict[str, Any]]:
        return [args for name, args in self.calls if name == "search"]


# --- World -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ChunkRef:
    id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    chunking_run_id: uuid.UUID
    embedding_run_id: uuid.UUID
    source_id: uuid.UUID
    content: str


@dataclass
class World:
    agent_key: str
    agent_id: uuid.UUID
    source_id: uuid.UUID
    document_id: uuid.UUID
    collection_id: uuid.UUID
    collection_name: str
    chunks: list[ChunkRef]
    actor_id: uuid.UUID


async def chunk_refs(session: AsyncSession, chunks: list[KnowledgeChunk]) -> list[ChunkRef]:
    refs = []
    for chunk in chunks:
        run = await session.scalar(
            select(KnowledgeIndexingRun).where(
                KnowledgeIndexingRun.chunking_run_id == chunk.chunking_run_id,
                KnowledgeIndexingRun.status == "verified",
            )
        )
        document = await session.get(KnowledgeDocument, chunk.document_id)
        assert document is not None
        refs.append(
            ChunkRef(
                id=chunk.id,
                document_id=chunk.document_id,
                version_id=chunk.version_id,
                chunking_run_id=chunk.chunking_run_id,
                embedding_run_id=run.embedding_run_id if run else uuid.uuid4(),
                source_id=document.source_id,
                content=chunk.content,
            )
        )
    return refs


async def collection_row(session: AsyncSession) -> KnowledgeVectorCollection:
    row = await session.scalar(
        select(KnowledgeVectorCollection).where(KnowledgeVectorCollection.space_key == SPACE)
    )
    if row is None:
        row = KnowledgeVectorCollection(
            name=f"test_retrieval_{uuid.uuid4().hex[:8]}",
            space_key=SPACE,
            provider="fake",
            model=MODEL,
            model_revision=None,
            dimensions=DIMS,
            distance="cosine",
            normalization="l2",
            input_version="1",
            config_version=1,
        )
        session.add(row)
        await session.flush()
    return row


async def map_role(session: AsyncSession, agent_id: uuid.UUID, role: str) -> None:
    role_id = await session.scalar(select(Role.id).where(Role.name == role))
    session.add(KnowledgeAgentRole(agent_id=agent_id, role_id=role_id, reason="test"))
    await session.flush()


async def build_world(
    session: AsyncSession, *, chunks: int = 3, roles: tuple[str, ...] = ("coach",)
) -> World:
    """An active agent (ceiling internal) mapped to ``roles``, with a source-level retrieve rule
    on one public source holding one active document whose chunks are verified in the collection."""
    actor = await make_actor(session)
    collection = await collection_row(session)
    source = await make_source(session)
    document = await make_document(
        session, source.id, title="Booking guide", canonical_url="https://example.com/booking"
    )
    _, created = await active_version(session, actor, document.id, chunks=chunks, collection=collection)
    agent = await make_agent(
        session, registry_key=f"test_{uuid.uuid4().hex[:8]}", max_sensitivity_level="internal"
    )
    await knowledge_service.set_agent_access(
        session, actor, agent.id, AccessLevel.RETRIEVE, source_id=source.id
    )
    for role in roles:
        await map_role(session, agent.id, role)
    refs = await chunk_refs(session, created)
    await session.commit()
    return World(
        agent_key=agent.registry_key or "",
        agent_id=agent.id,
        source_id=source.id,
        document_id=document.id,
        collection_id=collection.id,
        collection_name=collection.name,
        chunks=refs,
        actor_id=actor.id,
    )


def hit(ref: ChunkRef, score: float, **override: Any) -> SearchHit:
    payload: dict[str, Any] = {
        "payload_version": 1,
        "space_key": SPACE,
        "source_id": str(ref.source_id),
        "document_id": str(ref.document_id),
        "version_id": str(ref.version_id),
        "chunk_id": str(ref.id),
        "chunking_run_id": str(ref.chunking_run_id),
        "embedding_run_id": str(ref.embedding_run_id),
        "chunk_index": 0,
        "heading_path": ["untrusted payload heading"],
    }
    point = override.pop("point_id", None)
    payload.update(override)
    return SearchHit(id=point or point_id(SPACE, ref.id), score=score, payload=payload)


# --- Fixtures ----------------------------------------------------------------------------------------


@dataclass
class Ctx:
    api: ApiHelper
    world: World
    index: FakeIndex
    service: FakeEmbeddingService
    tokens: dict[str, str] = field(default_factory=dict)

    def token(self, role: str) -> str:
        if role not in self.tokens:
            email = f"{role}-{uuid.uuid4().hex[:6]}@example.com"
            self.api.create_user(email, roles=[role])
            self.tokens[role] = self.api.login_token(email)
        return self.tokens[role]

    def search(self, role: str | None = "coach", *, key: str | None = None, **body: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.token(role)}"} if role else {}
        payload = {"query": QUERY} | body
        return self.api.client.post(
            f"/api/v1/knowledge/agents/{key or self.world.agent_key}/retrieval/search",
            json=payload,
            headers=headers,
        )

    def run(self, fn: Callable[[AsyncSession], Any]) -> Any:
        return self.api.run(fn)

    def events(self) -> list[dict[str, Any]]:
        async def _rows(session: AsyncSession) -> list[dict[str, Any]]:
            rows = await session.execute(
                text("SELECT * FROM knowledge_retrieval_events ORDER BY created_at, id")
            )
            return [dict(r._mapping) for r in rows.all()]

        return self.run(_rows)

    def all_hit(self, *scores: float) -> None:
        self.index.hits = [hit(ref, score) for ref, score in zip(self.world.chunks, scores, strict=False)]


SETTINGS: dict[str, Any] = {
    "RETRIEVAL_AUDIT_HMAC_KEY": SecretStr(HMAC_KEY),
    "EMBEDDING_PROVIDER": "fake",
    "EMBEDDING_MODEL": MODEL,
    "EMBEDDING_DIMENSIONS": DIMS,
    "EMBEDDING_MODEL_REVISION": None,
    "QUERY_EMBEDDING_SERVICE_TOKEN": SecretStr(SERVICE_TOKEN),
}


def make_ctx(make_api: Callable[..., ApiHelper], **overrides: Any) -> Ctx:
    api = make_api(**(SETTINGS | overrides))
    world = api.run(build_world)
    index, service = FakeIndex(), FakeEmbeddingService()
    index.metadata = dict(
        metadata_for(api.run(lambda s: s.get(KnowledgeVectorCollection, world.collection_id)))
    )
    client = QueryEmbeddingClient(
        base_url="http://127.0.0.1:8090",
        token=SecretStr(SERVICE_TOKEN),
        expected_model=MODEL,
        expected_dimension=DIMS,
        expected_revision=None,
        max_query_chars=api.app.state.settings.QUERY_EMBEDDING_MAX_QUERY_CHARS,
        timeout_seconds=5,
        transport=httpx.MockTransport(service.handler),
    )
    api.app.dependency_overrides[get_query_embedder] = lambda: client
    api.app.dependency_overrides[get_retrieval_index] = lambda: index
    return Ctx(api, world, index, service)


@pytest.fixture
def ctx(make_api: Callable[..., ApiHelper]) -> Ctx:
    return make_ctx(make_api)


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.fixture
def logs(ctx: Ctx) -> Iterator[ListHandler]:
    """Every log line (attached after the app configured logging, so nothing is missed)."""
    handler = ListHandler()
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


def ok(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()


def error(response: httpx.Response, status: int, code: str | None = None) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()["error"]
    if code is not None:
        assert body["code"] == code, body
    return body


def expected_hmac(query: str) -> str:
    return hmac.new(
        HMAC_KEY.encode(), unicodedata.normalize("NFC", query).encode(), hashlib.sha256
    ).hexdigest()


def result_ids(body: dict[str, Any]) -> list[str]:
    return [r["chunk_id"] for r in body["results"]]


# --- Authentication -----------------------------------------------------------------------------------


def test_a_token_is_required(ctx: Ctx) -> None:
    error(ctx.search(None), 401, "not_authenticated")
    response = ctx.api.client.post(
        f"/api/v1/knowledge/agents/{ctx.world.agent_key}/retrieval/search",
        json={"query": QUERY},
        headers={"Authorization": "Bearer not-a-valid-token"},
    )
    error(response, 401, "not_authenticated")
    assert ctx.events() == [] and ctx.index.calls == [] and ctx.service.queries == []


def test_a_user_without_knowledge_read_is_refused(ctx: Ctx) -> None:
    ctx.api.scalar(
        "DELETE FROM role_permissions WHERE role_id = (SELECT id FROM roles WHERE name = 'coach') "
        "AND permission_id = (SELECT id FROM permissions WHERE code = 'knowledge.read') RETURNING id"
    )
    error(ctx.search("coach"), 403, "permission_denied")
    (event,) = ctx.events()
    assert (event["outcome"], event["agent_id"], event["returned_count"]) == ("denied", ctx.world.agent_id, 0)
    assert ctx.index.calls == [] and ctx.service.queries == []


@pytest.mark.parametrize("role", ["member", "super_admin", "owner"])
def test_roles_without_a_mapping_are_refused(ctx: Ctx, role: str) -> None:
    """No implicit access, not even for super_admin or owner (D7)."""
    ctx.all_hit(0.9)
    error(ctx.search(role), 403, "permission_denied")
    assert ctx.index.calls == [] and ctx.service.queries == []  # nothing before authorisation
    (event,) = ctx.events()
    assert event["outcome"] == "denied" and event["returned_count"] == 0


def test_unknown_and_inactive_agents_look_the_same(ctx: Ctx) -> None:
    async def deactivate(session: AsyncSession) -> None:
        agent = await session.get(KnowledgeAgent, ctx.world.agent_id)
        agent.is_active = False
        await session.commit()

    unknown = error(ctx.search(key="test_doesnotexist"), 403, "permission_denied")
    ctx.run(deactivate)
    inactive = error(ctx.search(), 403, "permission_denied")
    assert unknown["message"] == inactive["message"] and set(unknown) == set(inactive)
    unknown_event, inactive_event = ctx.events()
    assert unknown_event["agent_id"] is None and inactive_event["agent_id"] == ctx.world.agent_id
    assert {unknown_event["outcome"], inactive_event["outcome"]} == {"denied"}
    assert ctx.index.calls == [] and ctx.service.queries == []


def test_a_malformed_agent_key_is_rejected_before_anything_else(ctx: Ctx) -> None:
    error(ctx.search(key="Owner%20Agent"), 422, "validation_error")
    assert ctx.index.calls == []


# --- Successful retrieval -------------------------------------------------------------------------------


def test_a_mapped_coach_gets_authorised_chunks_in_similarity_order(ctx: Ctx, logs: ListHandler) -> None:
    first, second, third = ctx.world.chunks
    ctx.index.hits = [hit(second, 0.71), hit(first, 0.93), hit(third, 0.42)]
    body = ok(ctx.search(limit=2))

    assert (body["agent_key"], body["limit"], body["count"]) == (ctx.world.agent_key, 2, 2)
    assert result_ids(body) == [str(first.id), str(second.id)]
    top = body["results"][0]
    assert top["rank"] == 1 and top["score"] == pytest.approx(0.93)
    assert top["content"] == first.content  # text from PostgreSQL, never from the payload
    assert top["document_title"] == "Booking guide" and top["source_url"] == "https://example.com/booking"
    assert top["heading_path"] == []  # from PostgreSQL (none here), never the payload's
    assert set(top) == {
        "rank", "score", "chunk_id", "document_id", "version_id", "document_title", "source_url",
        "chunk_index", "heading_path", "page_start", "page_end", "content",
    }  # fmt: skip
    assert ctx.service.queries == [NORMALIZED]
    (search,) = ctx.index.searched()
    assert search["name"] == ctx.world.collection_name and search["vector"] == UNIT
    assert search["limit"] == 8  # 2 x RETRIEVAL_CANDIDATE_MULTIPLIER (4)
    assert search["any_of"] == {"source_id": [str(ctx.world.source_id)], "document_id": []}

    (event,) = ctx.events()
    assert event["outcome"] == "ok" and event["endpoint"] == "search"
    assert (event["agent_id"], event["collection_id"]) == (ctx.world.agent_id, ctx.world.collection_id)
    assert (event["k"], event["candidate_count"], event["authorized_count"], event["returned_count"]) == (
        2,
        3,
        3,
        2,
    )
    assert event["returned_chunk_ids"] == [first.id, second.id]
    assert (event["query_hmac"], event["query_key_id"]) == (expected_hmac(NORMALIZED), "k1")
    assert event["query_chars"] == len(NORMALIZED)
    stored = json.dumps(event, default=str)
    assert NORMALIZED not in stored and "coaching" not in stored and first.content not in stored

    text_ = "\n".join(logs.lines)
    assert "retrieval.search outcome=ok" in text_  # the handler does capture this module's lines
    for secret in ("coaching", NORMALIZED, HMAC_KEY, SERVICE_TOKEN, first.content):
        assert secret not in text_


@pytest.mark.parametrize("role", ["owner", "admin", "super_admin"])
def test_any_explicitly_mapped_role_may_search(make_api: Callable[..., ApiHelper], role: str) -> None:
    ctx = make_ctx(make_api)
    ctx.run(lambda s: _map_and_commit(s, ctx.world.agent_id, role))
    ctx.all_hit(0.8, 0.7)
    assert len(ok(ctx.search(role))["results"]) == 2


async def _map_and_commit(session: AsyncSession, agent_id: uuid.UUID, role: str) -> None:
    await map_role(session, agent_id, role)
    await session.commit()


def test_no_matches_is_an_empty_audited_answer(ctx: Ctx) -> None:
    body = ok(ctx.search())
    assert (body["count"], body["results"]) == (0, [])
    (event,) = ctx.events()
    assert (event["outcome"], event["candidate_count"], event["returned_count"]) == ("ok", 0, 0)
    assert event["query_hmac"] == expected_hmac(NORMALIZED)


def test_each_user_is_limited_to_a_number_of_searches_per_minute(
    make_api: Callable[..., ApiHelper],
) -> None:
    ctx = make_ctx(make_api, RETRIEVAL_USER_REQUESTS_PER_MINUTE=2)
    ok(ctx.search())
    error(ctx.search(query=""), 422)  # refused requests still count: each one cost a database round trip
    refused = ctx.search()
    error(refused, 429, "rate_limited")
    assert refused.headers["Retry-After"] == "60"
    error(ctx.search(), 429, "rate_limited")  # retrying does not reach the index either
    assert len(ctx.service.queries) == 1

    events = ctx.events()
    assert [e["outcome"] for e in events][-2:] == ["rate_limited", "rate_limited"]
    limited = events[-1]
    assert (limited["agent_id"], limited["returned_count"]) == (None, 0)

    # Another user is not affected, and rate-limited rows do not extend the first user's lockout.
    email = f"coach-{uuid.uuid4().hex[:6]}@example.com"
    ctx.api.create_user(email, roles=["coach"])
    ctx.tokens["coach"] = ctx.api.login_token(email)
    ok(ctx.search())


def test_a_limit_of_zero_turns_the_user_limit_off(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api, RETRIEVAL_USER_REQUESTS_PER_MINUTE=0)
    for _ in range(3):
        ok(ctx.search())


def test_the_default_limit_and_bounded_overfetching(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(
        make_api, RETRIEVAL_MAX_LIMIT=10, RETRIEVAL_CANDIDATE_MULTIPLIER=20, RETRIEVAL_MAX_CANDIDATES=25
    )
    ctx.all_hit(0.9, 0.8, 0.7)
    body = ok(ctx.search())
    assert body["limit"] == 5 and body["count"] == 3
    ok(ctx.search(limit=10))
    assert [s["limit"] for s in ctx.index.searched()] == [25, 25]  # min(k x 20, 25)


def test_ties_are_broken_by_point_id(ctx: Ctx) -> None:
    refs = ctx.world.chunks
    ctx.index.hits = [hit(ref, 0.5) for ref in reversed(refs)]
    body = ok(ctx.search())
    expected = sorted(refs, key=lambda ref: point_id(SPACE, ref.id))
    assert result_ids(body) == [str(ref.id) for ref in expected]


def test_at_most_twenty_chunk_ids_are_audited(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api, RETRIEVAL_MAX_LIMIT=20, RETRIEVAL_MAX_CANDIDATES=40)

    async def more(session: AsyncSession) -> list[ChunkRef]:
        actor = await make_actor(session)
        collection = await session.get(KnowledgeVectorCollection, ctx.world.collection_id)
        document = await make_document(session, ctx.world.source_id, title="Long guide")
        _, created = await active_version(session, actor, document.id, chunks=22, collection=collection)
        refs = await chunk_refs(session, created)
        await session.commit()
        return refs

    refs = ctx.run(more)
    ctx.index.hits = [hit(ref, 0.9 - i / 100) for i, ref in enumerate(refs)]
    body = ok(ctx.search(limit=20))
    assert body["count"] == 20
    (event,) = ctx.events()
    assert (event["returned_count"], len(event["returned_chunk_ids"])) == (20, 20)
    assert event["authorized_count"] == 22 and event["candidate_count"] == 22
    error(ctx.search(limit=21), 422, "validation_error")


# --- Agent authorisation changes ---------------------------------------------------------------------


def test_an_expired_rule_authorises_nothing(ctx: Ctx) -> None:
    async def expire(session: AsyncSession) -> None:
        rule = await session.scalar(
            select(KnowledgeAgentAccess).where(KnowledgeAgentAccess.agent_id == ctx.world.agent_id)
        )
        rule.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.commit()

    ctx.all_hit(0.9, 0.8)
    ctx.run(expire)
    body = ok(ctx.search())
    assert body["results"] == []
    assert ctx.service.queries == [] and ctx.index.calls == []  # no live content rule: nothing to search
    (event,) = ctx.events()
    assert (event["outcome"], event["returned_count"]) == ("ok", 0)


def test_a_rule_expiring_while_searching_is_honoured(ctx: Ctx) -> None:
    """The rule is live when the search starts and expired by the time PostgreSQL re-checks."""
    ctx.token("coach")  # log in first: user creation and password hashing must not use up the window
    rule_expiry = datetime.now(UTC) + timedelta(milliseconds=300)

    async def expire_soon(session: AsyncSession) -> None:
        rule = await session.scalar(
            select(KnowledgeAgentAccess).where(KnowledgeAgentAccess.agent_id == ctx.world.agent_id)
        )
        rule.expires_at = rule_expiry
        await session.commit()

    ctx.run(expire_soon)
    ctx.all_hit(0.9)
    ctx.index.delay = 0.6
    body = ok(ctx.search())
    assert body["results"] == [] and len(ctx.index.searched()) == 1


def test_a_revoked_rule_removes_access(ctx: Ctx) -> None:
    ctx.all_hit(0.9)
    assert ok(ctx.search())["count"] == 1
    ctx.api.scalar(
        "DELETE FROM knowledge_agent_access WHERE agent_id = :a RETURNING id", a=ctx.world.agent_id
    )
    assert ok(ctx.search())["results"] == []


def test_a_removed_role_mapping_is_refused(ctx: Ctx) -> None:
    ctx.all_hit(0.9)
    assert ok(ctx.search())["count"] == 1
    ctx.api.scalar("DELETE FROM knowledge_agent_roles WHERE agent_id = :a RETURNING id", a=ctx.world.agent_id)
    error(ctx.search(), 403, "permission_denied")
    assert ctx.events()[-1]["outcome"] == "denied"


def test_a_mapping_removed_during_the_search_is_honoured(ctx: Ctx) -> None:
    """Agent use is checked again in the validation transaction, after Qdrant answered."""
    ctx.all_hit(0.9)
    original = ctx.index.search

    async def search_then_unmap(*args: Any, **kwargs: Any) -> list[SearchHit]:
        hits = await original(*args, **kwargs)
        database = ctx.api.app.state.database
        async with database.session_factory() as session:
            await session.execute(
                text("DELETE FROM knowledge_agent_roles WHERE agent_id = :a"), {"a": ctx.world.agent_id}
            )
            await session.commit()
        return hits

    ctx.index.search = search_then_unmap  # type: ignore[method-assign]
    body = error(ctx.search(), 403, "permission_denied")
    assert "content" not in json.dumps(body)
    assert [e["outcome"] for e in ctx.events()] == ["denied"]


def test_the_sensitivity_ceiling_is_enforced(ctx: Ctx) -> None:
    async def confidential(session: AsyncSession) -> None:
        document = await session.get(KnowledgeDocument, ctx.world.document_id)
        document.sensitivity_level = "confidential"
        await session.commit()

    ctx.all_hit(0.9, 0.8)
    ctx.run(confidential)
    assert ok(ctx.search())["results"] == []  # above the agent's internal ceiling
    ctx.api.scalar(
        "UPDATE knowledge_agents SET max_sensitivity_level = 'confidential' WHERE id = :a RETURNING id",
        a=ctx.world.agent_id,
    )
    assert ok(ctx.search())["count"] == 2


def test_a_document_rule_overrides_the_source_rule(ctx: Ctx) -> None:
    async def deny_document(session: AsyncSession) -> None:
        actor = await make_actor(session)
        await knowledge_service.set_agent_access(
            session, actor, ctx.world.agent_id, AccessLevel.DENY, document_id=ctx.world.document_id
        )
        await session.commit()

    ctx.all_hit(0.9, 0.8)
    ctx.run(deny_document)
    assert ok(ctx.search())["results"] == []


def test_restricted_content_needs_a_document_rule(ctx: Ctx) -> None:
    ctx.api.scalar(
        "UPDATE knowledge_documents SET sensitivity_level = 'restricted' WHERE id = :d RETURNING id",
        d=ctx.world.document_id,
    )
    ctx.api.scalar(
        "UPDATE knowledge_agents SET max_sensitivity_level = 'restricted' WHERE id = :a RETURNING id",
        a=ctx.world.agent_id,
    )
    ctx.all_hit(0.9)
    assert ok(ctx.search())["results"] == []  # the source rule is not enough

    async def grant_document(session: AsyncSession) -> None:
        actor = await make_actor(session)
        await knowledge_service.set_agent_access(
            session, actor, ctx.world.agent_id, AccessLevel.RETRIEVE, document_id=ctx.world.document_id
        )
        await session.commit()

    ctx.run(grant_document)
    assert ok(ctx.search())["count"] == 1


def test_metadata_level_rules_return_no_content(ctx: Ctx) -> None:
    ctx.api.scalar(
        "UPDATE knowledge_agent_access SET access_level = 'metadata' WHERE agent_id = :a RETURNING id",
        a=ctx.world.agent_id,
    )
    ctx.all_hit(0.9)
    assert ok(ctx.search())["results"] == [] and ctx.index.calls == []


# --- Candidate validation in PostgreSQL --------------------------------------------------------------


def test_qdrant_filters_are_not_authorisation(ctx: Ctx) -> None:
    """The index ignores the filter and also returns chunks of a source the agent has no rule for."""

    async def foreign(session: AsyncSession) -> list[ChunkRef]:
        actor = await make_actor(session)
        collection = await session.get(KnowledgeVectorCollection, ctx.world.collection_id)
        source = await make_source(session)
        document = await make_document(session, source.id, title="Payroll secrets")
        _, created = await active_version(session, actor, document.id, chunks=2, collection=collection)
        refs = await chunk_refs(session, created)
        await session.commit()
        return refs

    foreign_refs = ctx.run(foreign)
    mine = ctx.world.chunks[0]
    ctx.index.hits = [hit(foreign_refs[0], 0.99), hit(foreign_refs[1], 0.98), hit(mine, 0.5)]
    body = ok(ctx.search())
    assert result_ids(body) == [str(mine.id)]
    raw = json.dumps(body)
    assert "Payroll" not in raw and all(
        str(ref.id) not in raw and str(ref.document_id) not in raw for ref in foreign_refs
    )
    (event,) = ctx.events()
    assert (event["candidate_count"], event["authorized_count"]) == (3, 1)
    assert event["returned_chunk_ids"] == [mine.id]


@pytest.mark.parametrize(
    "tamper",
    [
        "missing_chunk",
        "point_id",
        "space_key",
        "payload_version",
        "embedding_run",
        "document",
        "version",
        "chunking_run",
        "not_a_uuid",
        "nan_score",
    ],
)
def test_inconsistent_candidates_are_dropped(ctx: Ctx, tamper: str) -> None:
    good, bad = ctx.world.chunks[0], ctx.world.chunks[1]
    other = str(uuid.uuid4())
    tampered = {
        "missing_chunk": lambda: hit(
            ChunkRef(
                uuid.uuid4(),
                *[
                    getattr(bad, f)
                    for f in (
                        "document_id",
                        "version_id",
                        "chunking_run_id",
                        "embedding_run_id",
                        "source_id",
                        "content",
                    )
                ],
            ),
            0.99,
        ),
        "point_id": lambda: hit(bad, 0.99, point_id=str(uuid.uuid4())),
        "space_key": lambda: hit(bad, 0.99, space_key="fake:other:4:in1"),
        "payload_version": lambda: hit(bad, 0.99, payload_version=2),
        "embedding_run": lambda: hit(bad, 0.99, embedding_run_id=other),
        "document": lambda: hit(bad, 0.99, document_id=other),
        "version": lambda: hit(bad, 0.99, version_id=other),
        "chunking_run": lambda: hit(bad, 0.99, chunking_run_id=other),
        "not_a_uuid": lambda: hit(bad, 0.99, chunk_id="chunk-1"),
        "nan_score": lambda: SearchHit(id=hit(bad, 0).id, score=math.nan, payload=hit(bad, 0).payload),
    }[tamper]()
    ctx.index.hits = [tampered, hit(good, 0.5)]
    body = ok(ctx.search())
    assert result_ids(body) == [str(good.id)]
    assert str(bad.id) not in json.dumps(body) or tamper == "missing_chunk"
    (event,) = ctx.events()
    assert (event["candidate_count"], event["authorized_count"], event["returned_count"]) == (2, 1, 1)


def test_duplicate_hits_are_returned_once(ctx: Ctx) -> None:
    ref = ctx.world.chunks[0]
    ctx.index.hits = [hit(ref, 0.9), hit(ref, 0.9)]
    assert result_ids(ok(ctx.search())) == [str(ref.id)]


@pytest.mark.parametrize("change", ["document_archived", "source_paused", "version_archived"])
def test_content_that_stopped_being_retrievable_is_excluded(ctx: Ctx, change: str) -> None:
    statement = {
        "document_archived": "UPDATE knowledge_documents SET status = 'archived', archived_at = now() "
        "WHERE id = :d RETURNING id",
        "source_paused": "UPDATE knowledge_sources SET status = 'paused' WHERE id = "
        "(SELECT source_id FROM knowledge_documents WHERE id = :d) RETURNING id",
        "version_archived": "UPDATE knowledge_document_versions SET status = 'archived' "
        "WHERE document_id = :d RETURNING id",
    }[change]
    ctx.all_hit(0.9, 0.8)
    assert ok(ctx.search())["count"] == 2
    ctx.api.scalar(statement, d=ctx.world.document_id)
    assert ok(ctx.search())["results"] == []


def test_a_superseded_version_is_never_served(ctx: Ctx) -> None:
    old = ctx.world.chunks

    async def new_version(session: AsyncSession) -> list[ChunkRef]:
        actor = await make_actor(session)
        collection = await session.get(KnowledgeVectorCollection, ctx.world.collection_id)
        _, created = await active_version(
            session, actor, ctx.world.document_id, content="v2", chunks=1, collection=collection
        )
        refs = await chunk_refs(session, created)
        await session.commit()
        return refs

    (new,) = ctx.run(new_version)
    ctx.index.hits = [hit(old[0], 0.99), hit(old[1], 0.98), hit(new, 0.5)]
    assert result_ids(ok(ctx.search())) == [str(new.id)]


def test_chunks_without_a_verified_indexing_run_are_excluded(ctx: Ctx) -> None:
    """Chunks of the current version that were never verified in Qdrant (another chunking run)."""

    async def unverified(session: AsyncSession) -> list[ChunkRef]:
        document = await session.get(KnowledgeDocument, ctx.world.document_id)
        from app.modules.knowledge.models import KnowledgeDocumentVersion

        version = await session.get(KnowledgeDocumentVersion, document.current_version_id)
        run = await make_chunking_run(
            session, version, 1, status="superseded", superseded_at=datetime.now(UTC)
        )
        created = await add_chunks(session, version, 1, indexed=False, run=run)
        refs = await chunk_refs(session, created)
        await session.commit()
        return refs

    (fresh,) = ctx.run(unverified)
    ctx.index.hits = [hit(fresh, 0.99), hit(ctx.world.chunks[0], 0.5)]
    assert result_ids(ok(ctx.search())) == [str(ctx.world.chunks[0].id)]


def test_chunks_verified_only_in_another_collection_are_excluded(ctx: Ctx) -> None:
    async def elsewhere(session: AsyncSession) -> list[ChunkRef]:
        actor = await make_actor(session)
        document = await make_document(session, ctx.world.source_id, title="Indexed elsewhere")
        _, created = await active_version(session, actor, document.id, chunks=1)  # the fixture collection
        refs = await chunk_refs(session, created)
        await session.commit()
        return refs

    (other,) = ctx.run(elsewhere)
    ctx.index.hits = [hit(other, 0.99), hit(ctx.world.chunks[0], 0.5)]
    assert result_ids(ok(ctx.search())) == [str(ctx.world.chunks[0].id)]


def test_a_version_that_was_never_activated_is_not_served(ctx: Ctx) -> None:
    """Approved, chunked and verified in Qdrant, but not activated: the document is not active."""

    async def indexed_not_active(session: AsyncSession) -> list[ChunkRef]:
        actor = await make_actor(session)
        collection = await session.get(KnowledgeVectorCollection, ctx.world.collection_id)
        document = await make_document(session, ctx.world.source_id, title="Draft")
        version = await approved_version(session, actor, document.id)
        created = await add_chunks(session, version, 1, collection=collection)
        refs = await chunk_refs(session, created)
        await session.commit()
        return refs

    (draft,) = ctx.run(indexed_not_active)
    ctx.index.hits = [hit(draft, 0.99), hit(ctx.world.chunks[0], 0.5)]
    body = ok(ctx.search())
    assert result_ids(body) == [str(ctx.world.chunks[0].id)] and "Draft" not in json.dumps(body)


# --- Input --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "field_"),
    [
        ({"query": "   \n\t "}, "query"),
        ({"query": "x" * 2001}, "query"),
        ({"limit": 0}, "limit"),
        ({"limit": 11}, "limit"),
    ],
)
def test_invalid_input_is_refused_and_audited(ctx: Ctx, body: dict[str, Any], field_: str) -> None:
    details = error(ctx.search(**body), 422, "validation_error")["details"]
    assert details[0]["field"] == field_
    (event,) = ctx.events()
    assert event["outcome"] == "invalid" and event["returned_count"] == 0
    assert ctx.index.calls == [] and ctx.service.queries == []
    assert "x" * 50 not in json.dumps(details)


@pytest.mark.parametrize(
    "body", [{"query": QUERY, "top_k": 3}, {"query": 42}, {"limit": "5"}, {"query": "x" * 40_001}]
)
def test_malformed_bodies_are_rejected_by_the_schema(ctx: Ctx, body: dict[str, Any]) -> None:
    response = ctx.api.client.post(
        f"/api/v1/knowledge/agents/{ctx.world.agent_key}/retrieval/search",
        json={"query": QUERY} | body if "query" not in body else body,
        headers={"Authorization": f"Bearer {ctx.token('coach')}"},
    )
    error(response, 422, "validation_error")
    assert ctx.index.calls == [] and "x" * 50 not in response.text


def test_invalid_input_from_an_unauthorised_user_is_a_403(ctx: Ctx) -> None:
    error(ctx.search("member", query="   "), 403, "permission_denied")


# --- Query embedding failures ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "status", "code", "outcome"),
    [
        ("timeout", 504, "query_embedding_timeout", "unavailable"),
        ("down", 503, "query_embedding_unavailable", "unavailable"),
        ("busy", 503, "query_embedding_busy", "rate_limited"),
        ("nan", 502, "query_embedding_invalid_response", "unavailable"),
        ("inf", 502, "query_embedding_invalid_response", "unavailable"),
        ("wrong_dimension", 502, "query_embedding_invalid_response", "unavailable"),
        ("short_vector", 502, "query_embedding_invalid_response", "unavailable"),
        ("not_normalized", 502, "query_embedding_invalid_response", "unavailable"),
        ("other_model", 502, "query_embedding_invalid_response", "unavailable"),
    ],
)
def test_embedding_failures_are_controlled_and_audited(
    ctx: Ctx, mode: str, status: int, code: str, outcome: str
) -> None:
    ctx.service.mode = mode
    ctx.all_hit(0.9)
    response = ctx.search()
    error(response, status, code)
    assert "Retry-After" in response.headers if mode == "busy" else True
    assert ctx.index.calls == []  # Qdrant is never searched without a valid query vector
    (event,) = ctx.events()
    assert (event["outcome"], event["returned_count"], event["query_hmac"]) == (
        outcome,
        0,
        expected_hmac(NORMALIZED),
    )


def test_no_query_embedding_client_means_unavailable(ctx: Ctx) -> None:
    ctx.api.app.dependency_overrides[get_query_embedder] = lambda: None
    error(ctx.search(), 503, "retrieval_unavailable")
    assert ctx.events()[0]["outcome"] == "unavailable"


def test_a_vector_from_another_embedding_space_is_never_searched(make_api: Callable[..., ApiHelper]) -> None:
    """The service reports a revision the collection does not have (another space)."""
    ctx = make_ctx(make_api)
    original = ctx.service.handler

    def with_revision(request: httpx.Request) -> httpx.Response:
        response = original(request)
        body = json.loads(response.content)
        body["model_revision"] = "0123456789abcdef0123456789abcdef01234567"
        return httpx.Response(200, json=body)

    client = QueryEmbeddingClient(
        base_url="http://127.0.0.1:8090",
        token=SecretStr(SERVICE_TOKEN),
        expected_model=MODEL,
        expected_dimension=DIMS,
        expected_revision=None,  # the client alone would accept it
        max_query_chars=2000,
        timeout_seconds=5,
        transport=httpx.MockTransport(with_revision),
    )
    ctx.api.app.dependency_overrides[get_query_embedder] = lambda: client
    ctx.all_hit(0.9)
    error(ctx.search(), 503, "retrieval_unavailable")
    assert ctx.index.calls == []


# --- Collection and Qdrant failures --------------------------------------------------------------------


def test_no_serving_collection_means_unavailable(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api, EMBEDDING_MODEL="a-model-with-no-collection")
    error(ctx.search(), 503, "retrieval_unavailable")
    assert ctx.index.calls == [] and ctx.service.queries == []
    (event,) = ctx.events()
    assert (event["outcome"], event["collection_id"]) == ("unavailable", None)


def test_a_retired_collection_is_not_searched(ctx: Ctx) -> None:
    ctx.api.scalar("UPDATE knowledge_vector_collections SET status = 'retired' RETURNING id")
    error(ctx.search(), 503, "retrieval_unavailable")
    assert ctx.index.calls == []


@pytest.mark.parametrize("problem", ["missing", "dimensions", "distance", "metadata"])
def test_an_unusable_live_collection_is_never_searched(ctx: Ctx, problem: str) -> None:
    info = CollectionInfo(
        name=ctx.world.collection_name,
        dimensions=8 if problem == "dimensions" else DIMS,
        distance="dot" if problem == "distance" else "cosine",
        metadata=ctx.index.metadata | ({"space_key": "fake:other:4:in1"} if problem == "metadata" else {}),
        points_count=0,
        indexed_vectors_count=0,
        status="green",
    )
    ctx.index.info_override = None if problem == "missing" else info
    error(ctx.search(), 503, "retrieval_unavailable")
    assert ctx.index.searched() == []
    assert ctx.events()[0]["outcome"] == "unavailable"


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (VectorStoreError("qdrant_unavailable", retryable=True), 503, "retrieval_unavailable"),
        (VectorStoreError("qdrant_timeout", retryable=True), 504, "retrieval_timeout"),
        (VectorStoreError("collection_not_found"), 503, "retrieval_unavailable"),
        (VectorStoreError("qdrant_unauthorized"), 503, "retrieval_unavailable"),
    ],
)
def test_qdrant_failures_are_controlled(ctx: Ctx, failure: VectorStoreError, status: int, code: str) -> None:
    ctx.index.search_error = failure
    body = error(ctx.search(), status, code)
    assert "qdrant" not in body["message"].lower()
    assert ctx.events()[0]["outcome"] == "unavailable"


def test_a_slow_qdrant_is_cut_off(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api, RETRIEVAL_QDRANT_TIMEOUT_SECONDS=1)
    ctx.index.delay = 3
    ctx.all_hit(0.9)
    error(ctx.search(), 504, "retrieval_timeout")
    assert ctx.events()[0]["outcome"] == "unavailable"


# --- Audit -------------------------------------------------------------------------------------------


def test_without_an_audit_key_nothing_is_searched(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api, RETRIEVAL_AUDIT_HMAC_KEY=None)
    ctx.all_hit(0.9)
    error(ctx.search(), 503, "retrieval_audit_unavailable")
    assert ctx.index.calls == [] and ctx.service.queries == [] and ctx.events() == []


def test_an_audit_write_failure_returns_no_results(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.all_hit(0.9)

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr(search_module, "record_retrieval_event", broken)
    response = ctx.search()
    error(response, 503, "retrieval_audit_unavailable")
    assert ctx.world.chunks[0].content not in response.text and "disk" not in response.text


def test_a_database_failure_during_validation_fails_safely(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.all_hit(0.9)

    async def broken(*args: Any, **kwargs: Any) -> list[Any]:
        raise OperationalError("SELECT", {}, Exception("connection reset"))

    monkeypatch.setattr(search_module, "authorize_chunk_ids", broken)
    response = ctx.search()
    error(response, 503, "service_unavailable")
    assert ctx.world.chunks[0].content not in response.text and "reset" not in response.text
    assert ctx.events() == []  # nothing was returned, so nothing was recorded as served


def test_audit_rows_stay_append_only(ctx: Ctx) -> None:
    ctx.all_hit(0.9)
    ok(ctx.search())
    with pytest.raises(Exception, match=r"append-only|refused|not allowed|cannot"):
        ctx.api.scalar("UPDATE knowledge_retrieval_events SET outcome = 'denied' RETURNING id")
