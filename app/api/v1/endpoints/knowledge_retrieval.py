"""Retrieval search endpoint (Stage 3.8.4).

``POST /knowledge/agents/{agent_key}/retrieval/search`` returns the chunks most similar to a
query that the agent may use, for a user allowed to use the agent. The caller must be signed in;
everything else (``knowledge.read``, an active agent, an explicit role mapping, per-chunk access)
is decided in ``app.modules.retrieval.search`` from PostgreSQL, and every request is audited
there. Unknown, inactive and unmapped agents all answer the same 403.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request

from app.api.deps import CurrentUser, DbSession, SettingsDep
from app.integrations.qdrant.index import QdrantVectorIndex
from app.integrations.query_embedding import QueryEmbeddingClient
from app.modules.retrieval import search as retrieval
from app.modules.retrieval.hashing import QueryHasher
from app.modules.retrieval.schemas import RetrievalResult, RetrievalSearchRequest, RetrievalSearchResponse
from app.modules.vector_store.base import VectorIndex

router = APIRouter(prefix="/knowledge/agents", tags=["knowledge retrieval"])

AGENT_KEY = r"^[a-z][a-z0-9_-]{0,63}$"


def get_query_embedder(request: Request) -> QueryEmbeddingClient | None:
    return getattr(request.app.state, "query_embedding", None)


def get_retrieval_index(request: Request, settings: SettingsDep) -> VectorIndex | None:
    qdrant = getattr(request.app.state, "qdrant", None)
    if qdrant is None:
        return None
    return QdrantVectorIndex(qdrant.client, timeout_seconds=settings.RETRIEVAL_QDRANT_TIMEOUT_SECONDS)


def get_query_hasher(settings: SettingsDep) -> QueryHasher:
    return QueryHasher.from_settings(settings)


@router.post("/{agent_key}/retrieval/search", response_model=RetrievalSearchResponse)
async def search(
    agent_key: Annotated[str, Path(pattern=AGENT_KEY)],
    body: RetrievalSearchRequest,
    user: CurrentUser,
    session: DbSession,
    settings: SettingsDep,
    embedder: Annotated[QueryEmbeddingClient | None, Depends(get_query_embedder)],
    index: Annotated[VectorIndex | None, Depends(get_retrieval_index)],
    hasher: Annotated[QueryHasher, Depends(get_query_hasher)],
) -> RetrievalSearchResponse:
    result = await retrieval.search(
        session,
        settings,
        user,
        agent_key,
        body.query,
        body.limit,
        embedder=embedder,
        index=index,
        hasher=hasher,
    )
    results = [
        RetrievalResult(
            rank=rank,
            score=item.score,
            chunk_id=item.chunk_id,
            document_id=item.document_id,
            version_id=item.version_id,
            document_title=item.document_title,
            source_url=item.source_url,
            chunk_index=item.chunk_index,
            heading_path=item.heading_path,
            page_start=item.page_start,
            page_end=item.page_end,
            content=item.content,
        )
        for rank, item in enumerate(result.results, start=1)
    ]
    return RetrievalSearchResponse(
        agent_key=result.agent_key, limit=result.limit, count=len(results), results=results
    )
