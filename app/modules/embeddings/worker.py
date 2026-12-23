"""Embedding worker: claims ``embedding`` jobs and embeds one chunking run in one embedding space.

Per job (claim, lease, heartbeat, fencing and retries come from ``LeasedJobWorker``):

1. Re-check the version and that the chunking run is still the version's current run.
2. Resolve the provider (built once per process) and ``load()`` it lazily under heartbeats: a
   local model is downloaded / read from the cache and loaded on the first job only. Then its
   embedding space (provider, model, revision, dimensions, input version).
   Reuse: a run for this chunking run and space already exists -> the job completes with it.
3. Verify every embeddable chunk against its stored checksum, build the exact input text and
   count its tokens with the model's own tokenizer.
4. Reuse vectors already computed in the same space for identical input (by input SHA-256,
   each verified against its own vector checksum); only the rest goes to the provider.
5. Enforce the job's token and cost limits *before* the first provider request.
6. Generate (batched, rate limited, retried, validated) while heartbeats keep the lease.
7. In one fenced transaction: supersede the version's current run in that space, insert the
   run and its vectors, complete the job, audit.

Never logged: chunk text, embedding input, vectors, provider credentials.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import ConflictError
from app.integrations.llm import EmbeddingNotConfiguredError
from app.integrations.llm.base import EmbeddingModelInfo, EmbeddingProvider, EmbeddingProviderError
from app.modules.chunking.chunker import EMBEDDABLE_TYPES, embedding_input
from app.modules.chunking.config import EMBEDDING_INPUT_VERSION
from app.modules.chunking.models import KnowledgeChunkingRun, RunStatus
from app.modules.embeddings import vectors as vec
from app.modules.embeddings.generation import (
    EmbeddingGenerator,
    EmbeddingInput,
    GenerationFailed,
    GenerationLimits,
    Usage,
)
from app.modules.embeddings.models import KnowledgeChunkEmbedding, KnowledgeEmbeddingRun
from app.modules.extraction.service import check_version_eligible
from app.modules.indexing.service import queue_indexing_after_embedding
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import IngestionJob, JobType
from app.modules.ingestion.worker import JobFailure, LeasedJobWorker
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import AuditEntity
from app.modules.knowledge.models import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeSource,
)

logger = logging.getLogger("app.embedder")
_LOOKUP_BATCH = 500


@dataclass(frozen=True, slots=True)
class EmbeddingBudget:
    max_tokens_per_job: int = 2_000_000
    max_cost_per_job: float | None = None  # USD
    price_per_million_tokens: float | None = None  # USD

    def estimate(self, tokens: int) -> Decimal | None:
        if self.price_per_million_tokens is None:
            return None
        return (Decimal(tokens) * Decimal(str(self.price_per_million_tokens)) / Decimal(1_000_000)).quantize(
            Decimal("0.000001")
        )


@dataclass(slots=True)
class _Item:
    chunk_id: uuid.UUID
    text: str
    input_sha256: str
    tokens: int
    vector: bytes | None = None
    vector_sha256: str | None = None
    reused: bool = False


def space_key(info: EmbeddingModelInfo, input_version: str) -> str:
    """``provider:model[:revision]:dimensions:in<version>``. The revision (first 12 characters
    of the commit hash, when the provider knows it) keeps vectors of different weights apart."""
    revision = f":{info.revision[:12]}" if info.revision else ""
    raw = f"{info.provider}:{info.model}{revision}:{info.dimensions}:in{input_version}".lower()
    safe = "".join(ch if ch.isalnum() or ch in "._:/-" else "-" for ch in raw)
    return safe[:200]


class EmbeddingWorker(LeasedJobWorker):
    job_type = JobType.EMBEDDING
    event_prefix = "embedding"
    logger = logger

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        provider_factory: Callable[[], EmbeddingProvider],
        *,
        limits: GenerationLimits | None = None,
        budget: EmbeddingBudget | None = None,
        generator_factory: Callable[[EmbeddingProvider, GenerationLimits], EmbeddingGenerator] | None = None,
        **kwargs: Any,
    ):
        super().__init__(session_factory, **kwargs)
        self._provider_factory = provider_factory
        self._limits = limits or GenerationLimits()
        self._budget = budget or EmbeddingBudget()
        self._generator_factory = generator_factory or EmbeddingGenerator
        self._provider: EmbeddingProvider | None = None  # built once; a local model loads once

    async def _process(self, job_id: uuid.UUID) -> None:
        started = time.monotonic()
        async with self._sessions() as session:
            job = await session.get(IngestionJob, job_id)
            if job is None or job.version_id is None:
                raise JobFailure("invalid_job", "The job has no document version.")
            run = await self._chunking_run(session, job)
            await self._recheck(session, run)
        provider, load_ms = await self._ready_provider(job_id)
        info = provider.get_model_info()
        input_version = str((run.config or {}).get("embedding_input_version", ""))
        if input_version != EMBEDDING_INPUT_VERSION:
            raise JobFailure(
                "input_version_unsupported", "The chunking run uses an unsupported embedding input."
            )
        space = space_key(info, input_version)

        existing = await self._existing_run(run.id, space)
        if existing is not None:
            await self._complete_reused(job_id, existing)
            return

        items = await self._items(run)
        await self._count_tokens(job_id, provider, items)
        await self._reuse_vectors(items, space, info.dimensions)
        pending = [item for item in items if item.vector is None]
        tokens = sum(item.tokens for item in pending)
        estimate = self._check_budget(tokens)

        usage = Usage()
        if pending:
            generator = self._generator_factory(provider, self._limits)
            inputs = [
                EmbeddingInput(key=i, text=item.text, tokens=item.tokens) for i, item in enumerate(pending)
            ]
            try:
                result = await self._with_heartbeat(job_id, generator.embed(inputs, usage))
            except GenerationFailed as exc:
                self.log_event(
                    "provider_failed",
                    job_id=str(job_id),
                    code=exc.code,
                    requests=usage.requests,
                    retries=usage.retries,
                )
                raise JobFailure(exc.code, exc.message, retryable=exc.retryable) from None
            for i, item in enumerate(pending):
                item.vector = vec.pack(result[i])
                item.vector_sha256 = vec.sha256(item.vector)
        duration = int((time.monotonic() - started) * 1000)
        await self._store(job_id, run, info, space, items, usage, tokens, estimate, duration, load_ms)

    async def _ready_provider(self, job_id: uuid.UUID) -> tuple[EmbeddingProvider, int | None]:
        """The process's provider, loaded. Returns the load time when this job loaded it."""
        if self._provider is None:
            try:
                self._provider = self._provider_factory()
            except EmbeddingNotConfiguredError as exc:
                raise JobFailure("embedding_not_configured", str(exc)[:200]) from None
        provider = self._provider
        started = time.monotonic()
        try:
            await self._with_heartbeat(job_id, provider.load())
        except EmbeddingProviderError as exc:
            self.log_event("model_load_failed", job_id=str(job_id), code=exc.code)
            raise JobFailure(exc.code, exc.message[:500], retryable=exc.retryable) from None
        elapsed = int((time.monotonic() - started) * 1000)
        return provider, (elapsed if elapsed >= 50 else None)  # a cached model "loads" instantly

    async def _count_tokens(self, job_id: uuid.UUID, provider: EmbeddingProvider, items: list[_Item]) -> None:
        try:
            counts = await self._with_heartbeat(
                job_id, asyncio.to_thread(provider.count_tokens, [item.text for item in items])
            )
        except EmbeddingProviderError as exc:
            raise JobFailure(exc.code, exc.message[:500], retryable=exc.retryable) from None
        if len(counts) != len(items):
            raise JobFailure("token_count_failed", "The tokenizer returned the wrong number of counts.")
        for item, count in zip(items, counts, strict=True):
            item.tokens = int(count)

    async def _chunking_run(self, session: AsyncSession, job: IngestionJob) -> KnowledgeChunkingRun:
        try:
            run_id = uuid.UUID(str((job.parameters or {}).get("chunking_run_id")))
        except ValueError:
            raise JobFailure("invalid_job", "The job names no chunking run.") from None
        run = await session.get(KnowledgeChunkingRun, run_id)
        if run is None or run.version_id != job.version_id:  # never another version's chunks
            raise JobFailure("chunking_run_not_found", "The chunking run does not belong to this version.")
        return run

    async def _recheck(self, session: AsyncSession, run: KnowledgeChunkingRun) -> None:
        document = await session.get(KnowledgeDocument, run.document_id)
        version = await session.get(KnowledgeDocumentVersion, run.version_id)
        source = await session.get(KnowledgeSource, run.source_id)
        if document is None or version is None or source is None:  # pragma: no cover - FKs
            raise JobFailure("input_not_found", "The document version no longer exists.")
        try:
            check_version_eligible(source, document, version)
        except ConflictError as exc:
            raise JobFailure("input_not_eligible", exc.message[:200]) from None
        current = await session.scalar(
            select(KnowledgeChunkingRun.status).where(KnowledgeChunkingRun.id == run.id)
        )
        if current != RunStatus.CURRENT:
            raise JobFailure("chunking_run_superseded", "A newer chunking run replaced this one.")

    def _check_budget(self, tokens: int) -> Decimal | None:
        budget = self._budget
        if tokens > budget.max_tokens_per_job:
            raise JobFailure(
                "token_budget_exceeded", f"The job needs {tokens} tokens, above the per-job limit."
            )
        estimate = budget.estimate(tokens)
        if budget.max_cost_per_job is not None:
            if estimate is None:
                raise JobFailure(
                    "cost_limit_without_price", "A cost limit is set but no price is configured."
                )
            if estimate > Decimal(str(budget.max_cost_per_job)):
                raise JobFailure("cost_budget_exceeded", "The estimated cost is above the per-job limit.")
        return estimate

    async def _items(self, run: KnowledgeChunkingRun) -> list[_Item]:
        async with self._sessions() as session:
            chunks = list(
                await session.scalars(
                    select(KnowledgeChunk)
                    .where(
                        KnowledgeChunk.chunking_run_id == run.id,
                        KnowledgeChunk.chunk_type.in_([t.value for t in EMBEDDABLE_TYPES]),
                    )
                    .order_by(KnowledgeChunk.chunk_index)
                )
            )
        if not chunks:
            raise JobFailure("no_chunks", "The chunking run has no embeddable chunks.")
        items: list[_Item] = []
        for chunk in chunks:
            if sha256(chunk.content.encode()).hexdigest() != chunk.content_hash:
                await self._integrity_failed(run, chunk.id)
                raise JobFailure("chunk_integrity_failed", "A chunk does not match its recorded checksum.")
            path = [str(p) for p in (chunk.metadata_ or {}).get("heading_path") or []]
            text = embedding_input(path, chunk.content)
            items.append(_Item(chunk.id, text, sha256(text.encode()).hexdigest(), 0))
        return items

    async def _reuse_vectors(self, items: list[_Item], space: str, dimensions: int) -> None:
        wanted = {item.input_sha256 for item in items}
        found: dict[str, tuple[bytes, str]] = {}
        shas = sorted(wanted)
        async with self._sessions() as session:
            for start in range(0, len(shas), _LOOKUP_BATCH):
                rows = await session.execute(
                    select(
                        KnowledgeChunkEmbedding.input_sha256,
                        KnowledgeChunkEmbedding.vector,
                        KnowledgeChunkEmbedding.vector_sha256,
                    ).where(
                        KnowledgeChunkEmbedding.space_key == space,
                        KnowledgeChunkEmbedding.dimensions == dimensions,
                        KnowledgeChunkEmbedding.input_sha256.in_(shas[start : start + _LOOKUP_BATCH]),
                    )
                )
                for input_sha, data, data_sha in rows:
                    if (
                        input_sha not in found
                        and vec.sha256(data) == data_sha
                        and len(data) == dimensions * 4
                    ):
                        found[input_sha] = (data, data_sha)
        for item in items:
            if item.input_sha256 in found:
                item.vector, item.vector_sha256 = found[item.input_sha256]
                item.reused = True

    async def _integrity_failed(self, run: KnowledgeChunkingRun, chunk_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            record_knowledge_event(
                session,
                "embedding.chunk_integrity_failed",
                AuditEntity.VERSION,
                run.version_id,
                actor_id=None,
                new_values={"chunking_run_id": run.id, "chunk_id": chunk_id},
            )
        self.log_event("chunk_integrity_failed", chunking_run_id=str(run.id), chunk_id=str(chunk_id))

    async def _existing_run(self, chunking_run_id: uuid.UUID, space: str) -> uuid.UUID | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(KnowledgeEmbeddingRun.id).where(
                    KnowledgeEmbeddingRun.chunking_run_id == chunking_run_id,
                    KnowledgeEmbeddingRun.space_key == space,
                )
            )

    async def _make_current(self, session: AsyncSession, run: KnowledgeEmbeddingRun) -> None:
        await session.execute(
            update(KnowledgeEmbeddingRun)
            .where(
                KnowledgeEmbeddingRun.version_id == run.version_id,
                KnowledgeEmbeddingRun.space_key == run.space_key,
                KnowledgeEmbeddingRun.status == RunStatus.CURRENT.value,
                KnowledgeEmbeddingRun.id != run.id,
            )
            .values(status=RunStatus.SUPERSEDED.value, superseded_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        if run.status != RunStatus.CURRENT:
            run.status, run.superseded_at = RunStatus.CURRENT.value, None
        await session.flush()

    async def _complete_reused(self, job_id: uuid.UUID, run_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, job_id)
            run = await session.get(KnowledgeEmbeddingRun, run_id, with_for_update=True)
            assert run is not None
            chunking_run = await session.get(KnowledgeChunkingRun, run.chunking_run_id)
            assert chunking_run is not None
            await self._recheck(session, chunking_run)
            await self._make_current(session, run)
            summary = {"embedding_run_id": str(run.id), "reused": True, "space_key": run.space_key}
            job = await jobs.complete_job(session, None, job_id, result_summary=summary)
            await self._queue_indexing(session, job, run)
            record_knowledge_event(
                session,
                "embedding.reused",
                AuditEntity.VERSION,
                run.version_id,
                actor_id=None,
                new_values={"job_id": job_id, "embedding_run_id": run.id},
            )
        self.log_event("reused", job_id=str(job_id), embedding_run_id=str(run_id))

    async def _queue_indexing(
        self, session: AsyncSession, job: IngestionJob, run: KnowledgeEmbeddingRun
    ) -> None:
        """``index=true`` requests (Stage 3.7): queue a Qdrant indexing job for the run."""
        if (job.parameters or {}).get("index"):
            await queue_indexing_after_embedding(session, job, run)

    async def _store(
        self,
        job_id: uuid.UUID,
        chunking_run: KnowledgeChunkingRun,
        info: EmbeddingModelInfo,
        space: str,
        items: list[_Item],
        usage: Usage,
        tokens: int,
        estimate: Decimal | None,
        duration_ms: int,
        load_ms: int | None = None,
    ) -> None:
        reused = sum(1 for item in items if item.reused)
        run = KnowledgeEmbeddingRun(
            id=uuid.uuid4(),
            job_id=job_id,
            chunking_run_id=chunking_run.id,
            version_id=chunking_run.version_id,
            status=RunStatus.CURRENT.value,
            provider=info.provider,
            model=info.model,
            dimensions=info.dimensions,
            space_key=space,
            input_version=EMBEDDING_INPUT_VERSION,
            model_revision=info.revision,
            tokenizer=info.tokenizer[:128],
            normalization=vec.NORMALIZATION,
            chunk_count=len(items),
            embedded_count=len(items) - reused,
            reused_count=reused,
            input_tokens=tokens,
            provider_tokens=usage.provider_tokens,
            request_count=usage.requests,
            retry_count=usage.retries,
            failed_batch_count=usage.failed_batches,
            estimated_cost=estimate,
            price_per_million_tokens=self._budget.price_per_million_tokens,
            duration_ms=duration_ms,
            usage={
                "provider_models": sorted(usage.provider_models),
                "execution": info.execution,
                "provider_ms": usage.provider_ms,
                "model_load_ms": load_ms,
                **{k: str(v)[:100] for k, v in sorted(info.details.items())},
            },
        )
        rows = [
            KnowledgeChunkEmbedding(
                embedding_run_id=run.id,
                chunking_run_id=chunking_run.id,
                chunk_id=item.chunk_id,
                space_key=space,
                dimensions=info.dimensions,
                input_sha256=item.input_sha256,
                vector=item.vector,
                vector_sha256=item.vector_sha256,
                reused=item.reused,
            )
            for item in items
        ]
        summary = {
            "embedding_run_id": str(run.id),
            "reused": False,
            "space_key": space,
            "chunk_count": run.chunk_count,
            "embedded_count": run.embedded_count,
            "reused_count": reused,
            "input_tokens": tokens,
            "requests": usage.requests,
            "retries": usage.retries,
            "provider_ms": usage.provider_ms,
            "estimated_cost": str(estimate) if estimate is not None else None,
        }
        try:
            async with self._sessions() as session, session.begin():
                await self._checkpoint(session, job_id)
                await self._recheck(session, chunking_run)
                # Supersede first: the one-current-run index is checked at each statement.
                await self._make_current(session, run)
                session.add(run)
                await session.flush()
                session.add_all(rows)
                await session.flush()
                job = await jobs.complete_job(session, None, job_id, result_summary=summary)
                await self._queue_indexing(session, job, run)
                record_knowledge_event(
                    session,
                    "embedding.completed",
                    AuditEntity.VERSION,
                    run.version_id,
                    actor_id=None,
                    new_values={"job_id": job_id, **summary},
                )
        except IntegrityError:
            existing = await self._existing_run(chunking_run.id, space)
            if existing is None:
                raise
            await self._complete_reused(job_id, existing)  # a concurrent identical run won
            return
        self.log_event(
            "completed",
            job_id=str(job_id),
            embedding_run_id=str(run.id),
            space_key=space,
            chunks=run.chunk_count,
            embedded=run.embedded_count,
            reused=reused,
            tokens=tokens,
            requests=usage.requests,
            retries=usage.retries,
            duration_ms=duration_ms,
        )
