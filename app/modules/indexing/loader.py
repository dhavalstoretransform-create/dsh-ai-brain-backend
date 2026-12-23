"""Read and verify the points of one embedding run from PostgreSQL (Stage 3.7).

Used by the indexing worker and by reconciliation repairs. Points are read in pages ordered by
chunk index, so memory stays bounded by the batch size whatever the document size. Every row
is checked before a point is built:

* the embedding row belongs to the embedding run, its space and its chunking run;
* the chunk belongs to that chunking run and to the run's version, and its content still
  matches ``content_hash``;
* the vector matches its SHA-256 and is finite, float32, unit length, with the run's dimensions.

A failed check raises ``PointRejected``; nothing is repaired or skipped.
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.chunking.models import KnowledgeChunkingRun
from app.modules.embeddings.models import KnowledgeChunkEmbedding, KnowledgeEmbeddingRun
from app.modules.indexing.points import PointSource, VectorInvalid, build_payload, point_id, validate_vector
from app.modules.knowledge.models import KnowledgeChunk, KnowledgeDocument


class PointRejected(Exception):
    def __init__(self, code: str, message: str, chunk_id: uuid.UUID | None = None):
        super().__init__(code)
        self.code = code
        self.message = message
        self.chunk_id = chunk_id


@dataclass(frozen=True, slots=True)
class BuiltPoint:
    id: str
    chunk_id: uuid.UUID
    chunk_index: int
    vector: list[float]
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RunContext:
    """The embedding run and what every one of its points shares."""

    embedding_run: KnowledgeEmbeddingRun
    chunking_run: KnowledgeChunkingRun
    language: str

    @classmethod
    async def load(cls, session: AsyncSession, embedding_run_id: uuid.UUID) -> "RunContext":
        run = await session.get(KnowledgeEmbeddingRun, embedding_run_id)
        if run is None:
            raise PointRejected("embedding_run_not_found", "The embedding run does not exist.")
        chunking = await session.get(KnowledgeChunkingRun, run.chunking_run_id)
        if chunking is None or chunking.version_id != run.version_id:  # pragma: no cover - FKs
            raise PointRejected("chunking_run_not_found", "The chunking run does not match the version.")
        document = await session.get(KnowledgeDocument, chunking.document_id)
        language = document.language if document is not None else "und"
        return cls(run, chunking, language)


async def count_embeddings(session: AsyncSession, embedding_run_id: uuid.UUID) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(KnowledgeChunkEmbedding)
            .where(KnowledgeChunkEmbedding.embedding_run_id == embedding_run_id)
        )
        or 0
    )


async def load_page(
    session: AsyncSession,
    ctx: RunContext,
    *,
    after_index: int,
    limit: int,
    chunk_ids: Collection[uuid.UUID] | None = None,
) -> list[BuiltPoint]:
    """Up to ``limit`` verified points with chunk index above ``after_index``."""
    erun = ctx.embedding_run
    statement = (
        select(KnowledgeChunkEmbedding, KnowledgeChunk)
        .join(KnowledgeChunk, KnowledgeChunk.id == KnowledgeChunkEmbedding.chunk_id)
        .where(
            KnowledgeChunkEmbedding.embedding_run_id == erun.id,
            KnowledgeChunk.chunk_index > after_index,
        )
        .order_by(KnowledgeChunk.chunk_index)
        .limit(limit)
    )
    if chunk_ids is not None:
        statement = statement.where(KnowledgeChunkEmbedding.chunk_id.in_(list(chunk_ids)))
    points: list[BuiltPoint] = []
    for emb, chunk in await session.execute(statement):
        points.append(build_point(ctx, emb, chunk))
    return points


def build_point(ctx: RunContext, emb: KnowledgeChunkEmbedding, chunk: KnowledgeChunk) -> BuiltPoint:
    erun, crun = ctx.embedding_run, ctx.chunking_run
    if (
        emb.space_key != erun.space_key
        or emb.dimensions != erun.dimensions
        or emb.chunking_run_id != crun.id
        or chunk.chunking_run_id != crun.id
        or chunk.version_id != erun.version_id
    ):
        raise PointRejected("relationship_mismatch", "An embedding does not belong to its run.", chunk.id)
    if sha256(chunk.content.encode()).hexdigest() != chunk.content_hash:
        raise PointRejected("chunk_integrity_failed", "A chunk does not match its checksum.", chunk.id)
    try:
        vector = validate_vector(emb.vector, dimensions=erun.dimensions, expected_sha256=emb.vector_sha256)
    except VectorInvalid as exc:
        raise PointRejected(exc.code, exc.message, chunk.id) from None
    metadata = chunk.metadata_ or {}
    source = PointSource(
        chunk_id=chunk.id,
        chunk_index=chunk.chunk_index,
        chunk_type=chunk.chunk_type,
        content_hash=chunk.content_hash,
        heading_path=[str(h) for h in metadata.get("heading_path") or []],
        page_start=chunk.page_start,
        page_end=chunk.page_end,
        input_sha256=emb.input_sha256,
        vector_sha256=emb.vector_sha256,
        source_id=crun.source_id,
        document_id=crun.document_id,
        version_id=crun.version_id,
        extraction_id=crun.extraction_id,
        chunking_run_id=crun.id,
        embedding_run_id=erun.id,
        space_key=erun.space_key,
        model=erun.model,
        model_revision=erun.model_revision,
        language=ctx.language,
    )
    return BuiltPoint(
        id=point_id(erun.space_key, chunk.id),
        chunk_id=chunk.id,
        chunk_index=chunk.chunk_index,
        vector=vector,
        payload=build_payload(source),
    )


async def point_ids(session: AsyncSession, embedding_run: KnowledgeEmbeddingRun) -> dict[str, uuid.UUID]:
    """Point ID -> chunk ID for every embedding of the run (no vectors read)."""
    rows = await session.scalars(
        select(KnowledgeChunkEmbedding.chunk_id).where(
            KnowledgeChunkEmbedding.embedding_run_id == embedding_run.id
        )
    )
    return {point_id(embedding_run.space_key, chunk_id): chunk_id for chunk_id in rows}
