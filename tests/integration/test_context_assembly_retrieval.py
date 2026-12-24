"""Stage 3.8.5 on top of the real Stage 3.8.4 search (local *_test database only).

``retrieval.search.search`` runs with real authorisation, audit and PostgreSQL validation; the
query embedding service (mocked transport) and Qdrant (scripted index) are the fakes of
test_retrieval_search_api.py. Its result goes straight into ``assemble_context``.
"""

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.knowledge_retrieval import get_query_embedder
from app.core.exceptions import PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.rag.context import (
    AssembledContext,
    ContextStatus,
    InvalidRetrievalResultError,
    assemble_context,
)
from app.modules.retrieval import search as search_module
from app.modules.retrieval.hashing import QueryHasher
from app.modules.vector_store.base import SearchHit
from tests.helpers import ApiHelper
from tests.integration.kms_fixtures import make_user
from tests.integration.test_retrieval_search_api import QUERY, SPACE, Ctx, hit, make_ctx

pytestmark = pytest.mark.postgres


def run_search(
    ctx: Ctx, *, roles: frozenset[str] = frozenset({"coach"}), limit: int = 5
) -> search_module.SearchResult:
    settings = ctx.api.app.state.settings
    embedder = ctx.api.app.dependency_overrides[get_query_embedder]()

    async def _search(session: AsyncSession) -> search_module.SearchResult:
        user_id = await make_user(session)
        await session.commit()
        user = AuthenticatedUser(
            id=user_id,
            email="ctx@example.com",
            first_name="C",
            last_name="X",
            is_verified=True,
            last_login_at=None,
            roles=roles,
            permissions=frozenset({"knowledge.read"}),
            session_id=uuid.uuid4(),
        )
        return await search_module.search(
            session,
            settings,
            user,
            ctx.world.agent_key,
            QUERY,
            limit,
            embedder=embedder,
            index=ctx.index,
            hasher=QueryHasher.from_settings(settings),
        )

    return ctx.run(_search)


def test_authorised_results_reach_context_assembly(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api)
    first, second, third = ctx.world.chunks
    stranger = uuid.uuid4()  # a hit for a chunk PostgreSQL does not know: never authorised
    ctx.index.hits = [
        hit(second, 0.71),
        hit(first, 0.93),
        hit(third, 0.42),
        SearchHit(
            id=str(uuid.uuid4()),
            score=0.99,
            payload={"payload_version": 1, "space_key": SPACE, "chunk_id": str(stranger)},
        ),
    ]
    found = run_search(ctx)
    context = assemble_context(found, ctx.api.app.state.settings)

    assert context.status is ContextStatus.OK and context.agent_key == ctx.world.agent_key
    assert [s.chunk_id for s in context.segments] == [first.id, second.id, third.id]
    assert stranger not in {s.chunk_id for s in context.segments} | {e.chunk_id for e in context.excluded}
    for segment, retrieved in zip(context.segments, found.results, strict=True):
        assert segment.retrieval_score == retrieved.score
        assert (segment.document_id, segment.version_id) == (retrieved.document_id, retrieved.version_id)
        assert segment.content == retrieved.content  # PostgreSQL text, never the payload
        assert segment.provenance.title == "Booking guide"
        assert segment.provenance.source_url == "https://example.com/booking"
        assert (
            segment.provenance.heading_path == []
        )  # the payload's "untrusted payload heading" never appears
        assert segment.trusted is False
    assert "untrusted payload heading" not in context.text
    assert context.budget.used_tokens <= context.budget.maximum_tokens
    assert AssembledContext.model_validate_json(context.model_dump_json()) == context
    (event,) = ctx.events()
    assert event["outcome"] == "ok" and event["returned_count"] == 3  # assembly adds no audit or query


def test_an_agent_without_retrievable_content_gives_an_explicit_empty_context(
    make_api: Callable[..., ApiHelper],
) -> None:
    ctx = make_ctx(make_api)
    ctx.index.hits = []
    context = assemble_context(run_search(ctx), ctx.api.app.state.settings)
    assert context.status is ContextStatus.NO_RESULTS and context.text == "" and not context.has_context


def test_a_refused_search_never_reaches_assembly(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api)
    ctx.all_hit(0.9, 0.8, 0.7)
    with pytest.raises(PermissionDeniedError):
        run_search(ctx, roles=frozenset({"member"}))  # no mapping: Stage 3.8.4 refuses, nothing to assemble


@pytest.mark.parametrize("tamper", ["score_order", "foreign_object"])
def test_tampered_retrieval_results_are_rejected(make_api: Callable[..., ApiHelper], tamper: str) -> None:
    ctx = make_ctx(make_api)
    ctx.all_hit(0.9, 0.8, 0.7)
    found = run_search(ctx)
    bad: Any
    if tamper == "score_order":
        bad = search_module.SearchResult(found.agent_key, found.limit, found.results[::-1])
    else:
        plain = [
            {"content": r.content, "score": r.score} for r in found.results
        ]  # dicts, not retrieved chunks
        bad = search_module.SearchResult(found.agent_key, found.limit, plain)
    with pytest.raises(InvalidRetrievalResultError):
        assemble_context(bad, ctx.api.app.state.settings)
