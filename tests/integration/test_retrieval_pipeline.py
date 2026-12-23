"""Stage 3.8.4 retrieval end to end against the local *_test database and the local Qdrant container.

Real extraction -> chunking -> fake embeddings (16 dims) -> real Qdrant indexing (the Stage 3.7
``Env``), then a search through the real Stage 3.8.3 service app (fake provider, served in-process
over ASGI) and the real client, the real Qdrant search, PostgreSQL validation and the audit.

The fake provider's vectors carry no meaning, so the expected ranking is computed by brute force
from the vectors stored in PostgreSQL: Qdrant must return exactly that order, restricted to what
the agent may use. Collections use a per-test ``test_kms_<hex>`` prefix and are deleted afterwards.
"""

import math
import struct
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.core.exceptions import PermissionDeniedError
from app.integrations.llm.fake import FakeEmbeddingProvider, fake_vector
from app.integrations.query_embedding import QueryEmbeddingClient
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.embeddings.models import KnowledgeChunkEmbedding
from app.modules.indexing.models import KnowledgeVectorCollection
from app.modules.knowledge.models import KnowledgeAgent, KnowledgeAgentRole, KnowledgeChunk
from app.modules.query_embedding.service import ModelStatus, create_query_embedding_app
from app.modules.retrieval import search as retrieval
from app.modules.retrieval.hashing import QueryHasher
from app.modules.retrieval.query import normalize_query
from app.modules.users.models import Role
from tests.integration.kms_fixtures import make_user
from tests.integration.test_qdrant_indexing import DIMS, Env, _retrieving_agent, env, qdrant_client  # noqa: F401 - pytest fixtures

pytestmark = [pytest.mark.postgres, pytest.mark.qdrant, pytest.mark.anyio]

HMAC_KEY = "pipeline-test-hmac-key-0123456789abcdef"
TOKEN = "pipeline-test-service-token-0123456789abcdef"
QUERY = "  What are the main   learning objectives?  "


def pipeline_settings() -> Settings:
    return get_settings().model_copy(
        update={
            "EMBEDDING_PROVIDER": "fake",
            "EMBEDDING_MODEL": "fake-embedding-v1",
            "EMBEDDING_DIMENSIONS": DIMS,
            "EMBEDDING_MODEL_REVISION": None,
            "RETRIEVAL_AUDIT_HMAC_KEY": SecretStr(HMAC_KEY),
            "QUERY_EMBEDDING_SERVICE_TOKEN": SecretStr(TOKEN),
        }
    )


@pytest.fixture
def world(env: Env) -> Env:  # noqa: F811 - the Stage 3.7 fixture, under a name local to this module
    return env


@pytest.fixture
async def embedder() -> AsyncIterator[QueryEmbeddingClient]:
    """The real service app (fake provider) and the real client, connected in-process."""
    settings = pipeline_settings()
    app = create_query_embedding_app(settings, provider=FakeEmbeddingProvider(dimensions=DIMS))
    async with app.router.lifespan_context(app):
        state = app.state.query_embedding
        for _ in range(200):
            if state.status is ModelStatus.READY:
                break
            await state.loader  # the fake provider loads at once
        assert state.status is ModelStatus.READY
        client = QueryEmbeddingClient.from_settings(settings, transport=httpx.ASGITransport(app=app))
        assert client is not None
        try:
            yield client
        finally:
            await client.close()


async def coach_agent(world: Env, version_id: uuid.UUID) -> tuple[str, uuid.UUID, AuthenticatedUser]:
    agent_id = await _retrieving_agent(world, version_id)  # active version + source-level retrieve rule
    key = f"test_{uuid.uuid4().hex[:8]}"
    async with world.db.session_factory() as session:
        agent = await session.get(KnowledgeAgent, agent_id)
        agent.registry_key = key
        role_id = await session.scalar(select(Role.id).where(Role.name == "coach"))
        session.add(KnowledgeAgentRole(agent_id=agent_id, role_id=role_id, reason="pipeline test"))
        user_id = await make_user(session)
        await session.commit()
    user = AuthenticatedUser(
        id=user_id,
        email="pipeline@example.com",
        first_name="Pipeline",
        last_name="Coach",
        is_verified=True,
        last_login_at=None,
        roles=frozenset({"coach"}),
        permissions=frozenset({"knowledge.read"}),
        session_id=uuid.uuid4(),
    )
    return key, agent_id, user


async def run_search(
    world: Env, embedder: QueryEmbeddingClient, user: AuthenticatedUser, key: str, limit: int | None = None
) -> retrieval.SearchResult:
    settings = pipeline_settings()
    async with world.db.session_factory() as session:
        return await retrieval.search(
            session,
            settings,
            user,
            key,
            QUERY,
            limit,
            embedder=embedder,
            index=world.index,
            hasher=QueryHasher.from_settings(settings),
        )


async def brute_force(world: Env, erun_id: uuid.UUID) -> list[tuple[uuid.UUID, float]]:
    """Every chunk of the embedding run, ranked by exact cosine similarity to the query."""
    query = fake_vector(normalize_query(QUERY), DIMS)
    rows = await world.chunks.rows(KnowledgeChunkEmbedding, embedding_run_id=erun_id)
    scored = []
    for row in rows:
        vector = struct.unpack(f"<{DIMS}f", row.vector)
        scored.append((row.chunk_id, math.fsum(a * b for a, b in zip(query, vector, strict=True))))
    return sorted(scored, key=lambda item: -item[1])


async def test_the_whole_pipeline_returns_exactly_the_authorised_nearest_chunks(
    world: Env, embedder: QueryEmbeddingClient
) -> None:
    version_id, crun_id, erun_id, run = await world.indexed()
    _, _, other_erun, other_run = await world.indexed()  # another source, no rule for it
    assert other_run.collection_id == run.collection_id  # same space, same Qdrant collection
    key, agent_id, user = await coach_agent(world, version_id)

    result = await run_search(world, embedder, user, key, limit=3)
    expected = await brute_force(world, erun_id)
    assert [r.chunk_id for r in result.results] == [chunk_id for chunk_id, _ in expected[:3]]
    for item, (_, score) in zip(result.results, expected, strict=False):
        assert item.score == pytest.approx(score, abs=1e-4)
        assert item.version_id == version_id

    chunks = {c.id: c for c in await world.chunks.rows(KnowledgeChunk, chunking_run_id=crun_id)}
    for item in result.results:
        assert item.content == chunks[item.chunk_id].content  # text from PostgreSQL

    # The other document is in the same collection and may even be closer; it is never returned.
    foreign = {chunk_id for chunk_id, _ in await brute_force(world, other_erun)}
    assert foreign and not foreign & {
        r.chunk_id for r in (await run_search(world, embedder, user, key, 10)).results
    }

    collection = await world.get(KnowledgeVectorCollection, run.collection_id)
    rows = (
        await world.sql(
            "SELECT outcome, agent_id, collection_id, k, candidate_count, authorized_count, returned_count, "
            "returned_chunk_ids, query_hmac, query_key_id, query_chars FROM knowledge_retrieval_events "
            "ORDER BY created_at"
        )
    ).all()
    first = rows[0]
    assert (first.outcome, first.agent_id, first.collection_id, first.k) == ("ok", agent_id, collection.id, 3)
    assert first.returned_count == 3 and first.returned_chunk_ids == [r.chunk_id for r in result.results]
    assert first.candidate_count >= first.authorized_count >= 3
    hasher = QueryHasher.from_settings(pipeline_settings())
    assert hasher.matches(normalize_query(QUERY), first.query_key_id, first.query_hmac)
    assert first.query_chars == len(normalize_query(QUERY))
    dump = str(await world.sql("SELECT * FROM knowledge_retrieval_events")).lower() + str(rows).lower()
    assert "learning objectives" not in dump


async def test_the_search_is_narrowed_to_the_agents_sources(
    world: Env, embedder: QueryEmbeddingClient
) -> None:
    """With the Qdrant filter, the requested candidates all come from the agent's source."""
    version_id, _, erun_id, _ = await world.indexed()
    await world.indexed()  # a second source with closer or farther chunks, outside the rule
    key, _, user = await coach_agent(world, version_id)
    result = await run_search(world, embedder, user, key, limit=5)
    own = await brute_force(world, erun_id)
    assert [r.chunk_id for r in result.results] == [c for c, _ in own[:5]]
    event = (
        await world.sql("SELECT candidate_count, authorized_count FROM knowledge_retrieval_events")
    ).one()
    assert event.candidate_count == event.authorized_count  # nothing from the other source was fetched


async def test_revoking_access_takes_effect_on_the_next_search(
    world: Env, embedder: QueryEmbeddingClient
) -> None:
    version_id, _, _, _ = await world.indexed()
    key, agent_id, user = await coach_agent(world, version_id)
    assert (await run_search(world, embedder, user, key)).results

    await world.sql("DELETE FROM knowledge_agent_access WHERE agent_id = :a", a=agent_id)
    assert (await run_search(world, embedder, user, key)).results == []

    await world.sql("DELETE FROM knowledge_agent_roles WHERE agent_id = :a", a=agent_id)
    with pytest.raises(PermissionDeniedError):
        await run_search(world, embedder, user, key)
    outcomes = [
        r.outcome
        for r in (await world.sql("SELECT outcome FROM knowledge_retrieval_events ORDER BY created_at")).all()
    ]
    assert outcomes == ["ok", "ok", "denied"]


async def test_reindexing_keeps_serving_only_the_verified_run(
    world: Env, embedder: QueryEmbeddingClient
) -> None:
    """After re-chunking and re-indexing, only chunks of the new verified run are returned, even
    though the old run's points are still in Qdrant until cleanup."""
    from tests.integration.test_chunking_embedding_worker import OTHER

    version_id, old_crun, _, _ = await world.indexed()
    key, _, user = await coach_agent(world, version_id)
    before = {r.chunk_id for r in (await run_search(world, embedder, user, key, 10)).results}
    old_chunks = {c.id for c in await world.chunks.rows(KnowledgeChunk, chunking_run_id=old_crun)}
    assert before and before <= old_chunks

    new_crun = await world.chunk_version(version_id, OTHER)
    new_erun = await world.embed(new_crun)
    await world.index_run(new_erun)
    after = {r.chunk_id for r in (await run_search(world, embedder, user, key, 10)).results}
    new_chunks = {c.id for c in await world.chunks.rows(KnowledgeChunk, chunking_run_id=new_crun)}
    assert after and after <= new_chunks and not after & old_chunks
