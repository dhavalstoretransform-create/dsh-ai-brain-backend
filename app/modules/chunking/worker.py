"""Chunking worker: claims ``chunking`` jobs and turns one extraction into one chunking run.

Per job (claim, lease, heartbeat, fencing and retries come from ``LeasedJobWorker``):

1. Re-check the version's eligibility against live state and load the extraction pinned in
   the job (it must be a successful extraction of this same version).
2. Reuse: if a run for this extraction and configuration hash exists, the job completes
   pointing at it (it becomes the version's current run again if it was superseded).
3. Read the extraction's metadata document and normalised text from private storage,
   verified by size and SHA-256 (a mismatch fails the job and is audited).
4. Plan the chunks (``StructureChunker``) in a worker thread while heartbeats keep the lease.
5. In one fenced transaction: supersede the version's current run, insert the new run and its
   chunks, complete the job, audit, and optionally queue an embedding job.

The content is data: it is parsed as JSON and text only, never executed or interpreted.
Never logged: chunk or document text, storage keys.
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import ConflictError
from app.integrations.storage.base import FileStorage, ObjectNotFoundError, StorageError
from app.modules.chunking.chunker import ChunkingFailed, ChunkPlan, StructureChunker, sections_from_metadata
from app.modules.chunking.config import STRATEGY, STRATEGY_VERSION, ChunkingConfig
from app.modules.chunking.models import KnowledgeChunkingRun, RunStatus
from app.modules.chunking.tokenizer import Tokenizer, TokenizerUnavailable, load_tokenizer
from app.modules.extraction.models import KnowledgeExtraction
from app.modules.extraction.service import (
    ExtractionIntegrityError,
    check_version_eligible,
    load_verified,
    output_ref,
)
from app.modules.extraction.types import ExtractionStatus, InputFormat
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import ACTIVE_JOB_STATUSES, IngestionJob, JobStatus, JobType
from app.modules.ingestion.worker import JobFailure, LeasedJobWorker
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import AuditEntity
from app.modules.knowledge.models import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeSource,
)

logger = logging.getLogger("app.chunker")
_CONFIG_KEYS = set(ChunkingConfig.model_fields)


class ChunkingWorker(LeasedJobWorker):
    job_type = JobType.CHUNKING
    event_prefix = "chunking"
    logger = logger

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        storage: FileStorage,
        *,
        tokenizer_loader: Callable[[str], Tokenizer] | None = None,
        **kwargs: Any,
    ):
        super().__init__(session_factory, **kwargs)
        self._storage = storage
        # Name (recorded in the job's configuration) -> tokenizer. Default: bundled tiktoken, or
        # a Hugging Face tokenizer fetched once and cached (see ``app.workers.chunker``).
        self._tokenizer_loader = tokenizer_loader or load_tokenizer

    # --- Processing -----------------------------------------------------------------------

    async def _process(self, job_id: uuid.UUID) -> None:
        started = time.monotonic()
        async with self._sessions() as session:
            job = await session.get(IngestionJob, job_id)
            if job is None or job.version_id is None or job.document_id is None:
                raise JobFailure("invalid_job", "The job has no document version.")
            parameters = dict(job.parameters or {})
            version_id, document_id = job.version_id, job.document_id
            await self._recheck(session, document_id, version_id)
            extraction = await self._extraction(session, parameters, version_id)
        config = self._config(parameters)

        existing = await self._existing_run(extraction.id, config.config_hash)
        if existing is not None:
            await self._complete_reused(job_id, existing, parameters)
            return

        document, text = await self._with_heartbeat(job_id, self._load_outputs(extraction, version_id))
        try:
            tokenizer = await self._with_heartbeat(
                job_id, asyncio.to_thread(self._tokenizer_loader, config.tokenizer)
            )
        except TokenizerUnavailable as exc:
            raise JobFailure("tokenizer_unavailable", str(exc)[:200], retryable=exc.retryable) from None
        try:
            sections = sections_from_metadata(document)
            chunker = StructureChunker(config, tokenizer)
            plan = await self._with_heartbeat(
                job_id,
                asyncio.to_thread(chunker.plan, sections, InputFormat(extraction.input_format), text),
            )
        except ChunkingFailed as exc:
            raise JobFailure(exc.code, exc.message) from None
        if not plan.embeddable:
            raise JobFailure("no_chunks", "The extraction produced no text to chunk.")
        duration = int((time.monotonic() - started) * 1000)
        await self._store(job_id, extraction, config, plan, parameters, duration)

    def _config(self, parameters: dict[str, Any]) -> ChunkingConfig:
        snapshot = parameters.get("config")
        if not isinstance(snapshot, dict):
            raise JobFailure("invalid_job", "The job has no chunking configuration.")
        if snapshot.get("strategy") != STRATEGY or snapshot.get("strategy_version") != STRATEGY_VERSION:
            raise JobFailure("strategy_changed", "The chunking strategy changed since the job was created.")
        try:
            config = ChunkingConfig(**{k: v for k, v in snapshot.items() if k in _CONFIG_KEYS})
        except ValueError:
            raise JobFailure("invalid_job", "The job's chunking configuration is invalid.") from None
        if config.snapshot() != snapshot:  # tokenizer or embedding-input version changed
            raise JobFailure(
                "strategy_changed", "The chunking configuration changed since the job was created."
            )
        return config

    async def _recheck(self, session: AsyncSession, document_id: uuid.UUID, version_id: uuid.UUID) -> None:
        document = await session.get(KnowledgeDocument, document_id)
        version = await session.get(KnowledgeDocumentVersion, version_id)
        if document is None or version is None or version.document_id != document_id:
            raise JobFailure("input_not_found", "The document version no longer exists.")
        source = await session.get(KnowledgeSource, document.source_id)
        if source is None:  # pragma: no cover - FK guarantees it
            raise JobFailure("input_not_found", "The source no longer exists.")
        try:
            check_version_eligible(source, document, version)
        except ConflictError as exc:
            raise JobFailure("input_not_eligible", exc.message[:200]) from None

    async def _extraction(
        self, session: AsyncSession, parameters: dict[str, Any], version_id: uuid.UUID
    ) -> KnowledgeExtraction:
        try:
            extraction_id = uuid.UUID(str(parameters.get("extraction_id")))
        except ValueError:
            raise JobFailure("invalid_job", "The job names no extraction.") from None
        extraction = await session.get(KnowledgeExtraction, extraction_id)
        if extraction is None or extraction.version_id != version_id:  # never another version's text
            raise JobFailure("extraction_not_found", "The extraction does not belong to this version.")
        if extraction.status != ExtractionStatus.SUCCEEDED:
            raise JobFailure("extraction_not_usable", "Only a successful extraction can be chunked.")
        return extraction

    async def _load_outputs(
        self, extraction: KnowledgeExtraction, version_id: uuid.UUID
    ) -> tuple[dict[str, Any], str]:
        loaded: dict[str, bytes] = {}
        for kind in ("metadata", "normalized"):
            key, sha, size = output_ref(extraction, kind)
            if key is None or sha is None or size is None:
                raise JobFailure("extraction_not_usable", "The extraction has no stored output.")
            try:
                loaded[kind] = await load_verified(self._storage, key, sha, size)
            except (ObjectNotFoundError, ExtractionIntegrityError) as exc:
                await self._integrity_failed(
                    extraction, version_id, kind, missing=isinstance(exc, ObjectNotFoundError)
                )
                raise JobFailure(
                    "integrity_failed", "A stored extraction output failed its integrity check."
                ) from None
            except (OSError, StorageError) as exc:
                raise JobFailure(
                    "storage_error", "A stored extraction output could not be read.", retryable=True
                ) from exc
        try:
            document = json.loads(loaded["metadata"])
            text = loaded["normalized"].decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise JobFailure("invalid_extraction", "The extraction output could not be parsed.") from None
        if not isinstance(document, dict):
            raise JobFailure("invalid_extraction", "The extraction metadata is not an object.")
        return document, text

    async def _integrity_failed(
        self, extraction: KnowledgeExtraction, version_id: uuid.UUID, kind: str, *, missing: bool
    ) -> None:
        async with self._sessions() as session, session.begin():
            record_knowledge_event(
                session,
                "chunking.integrity_failed",
                AuditEntity.VERSION,
                version_id,
                actor_id=None,
                new_values={"extraction_id": extraction.id, "kind": kind, "missing": missing},
            )
        self.log_event("integrity_failed", extraction_id=str(extraction.id), kind=kind)

    # --- Results --------------------------------------------------------------------------

    async def _existing_run(self, extraction_id: uuid.UUID, config_hash: str) -> uuid.UUID | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(KnowledgeChunkingRun.id).where(
                    KnowledgeChunkingRun.extraction_id == extraction_id,
                    KnowledgeChunkingRun.config_hash == config_hash,
                )
            )

    async def _make_current(self, session: AsyncSession, run: KnowledgeChunkingRun) -> None:
        """Supersede the version's current run (if another) and make ``run`` current."""
        now = datetime.now(UTC)
        await session.execute(
            update(KnowledgeChunkingRun)
            .where(
                KnowledgeChunkingRun.version_id == run.version_id,
                KnowledgeChunkingRun.status == RunStatus.CURRENT.value,
                KnowledgeChunkingRun.id != run.id,
            )
            .values(status=RunStatus.SUPERSEDED.value, superseded_at=now)
            .execution_options(synchronize_session=False)
        )
        if run.status != RunStatus.CURRENT:
            run.status, run.superseded_at = RunStatus.CURRENT.value, None
        await session.flush()

    async def _complete_reused(
        self, job_id: uuid.UUID, run_id: uuid.UUID, parameters: dict[str, Any]
    ) -> None:
        async with self._sessions() as session, session.begin():
            job = await self._checkpoint(session, job_id)
            assert job.document_id is not None and job.version_id is not None
            await self._recheck(session, job.document_id, job.version_id)
            run = await session.get(KnowledgeChunkingRun, run_id, with_for_update=True)
            assert run is not None
            await self._make_current(session, run)
            summary = {"chunking_run_id": str(run.id), "reused": True, "chunk_count": run.chunk_count}
            await jobs.complete_job(session, None, job_id, result_summary=summary)
            record_knowledge_event(
                session,
                "chunking.reused",
                AuditEntity.VERSION,
                run.version_id,
                actor_id=None,
                new_values={"job_id": job_id, "chunking_run_id": run.id},
            )
            await self._queue_embedding(session, job, run, parameters)
        self.log_event("reused", job_id=str(job_id), chunking_run_id=str(run_id))

    async def _store(
        self,
        job_id: uuid.UUID,
        extraction: KnowledgeExtraction,
        config: ChunkingConfig,
        plan: ChunkPlan,
        parameters: dict[str, Any],
        duration_ms: int,
    ) -> None:
        assert extraction.version_id is not None and extraction.document_id is not None
        embeddable = plan.embeddable
        run = KnowledgeChunkingRun(
            id=uuid.uuid4(),
            job_id=job_id,
            source_id=extraction.source_id,
            document_id=extraction.document_id,
            version_id=extraction.version_id,
            extraction_id=extraction.id,
            status=RunStatus.CURRENT.value,
            strategy=STRATEGY,
            strategy_version=STRATEGY_VERSION,
            tokenizer=config.tokenizer,
            config=config.snapshot(),
            config_hash=config.config_hash,
            chunk_count=len(plan.chunks),
            embeddable_count=len(embeddable),
            parent_count=len(plan.chunks) - len(embeddable),
            total_tokens=sum(c.token_count for c in embeddable),
            offsets_reliable=plan.offsets_reliable,
            warnings=plan.warnings,
            duration_ms=duration_ms,
        )
        ids = [uuid.uuid4() for _ in plan.chunks]
        chunks = [
            KnowledgeChunk(
                id=ids[c.index],
                document_id=run.document_id,
                version_id=run.version_id,
                chunking_run_id=run.id,
                chunk_index=c.index,
                chunk_type=c.chunk_type.value,
                parent_chunk_id=ids[c.parent_index] if c.parent_index is not None else None,
                content=c.content,
                content_hash=c.content_hash,
                token_count=c.token_count,
                char_start=c.char_start,
                char_end=c.char_end,
                page_start=c.page_start,
                page_end=c.page_end,
                metadata_=c.metadata,
            )
            for c in plan.chunks
        ]
        summary = {
            "chunking_run_id": str(run.id),
            "reused": False,
            "chunk_count": run.chunk_count,
            "embeddable_count": run.embeddable_count,
            "parent_count": run.parent_count,
            "total_tokens": run.total_tokens,
            "warnings": plan.warnings,
        }
        try:
            async with self._sessions() as session, session.begin():
                job = await self._checkpoint(session, job_id)
                await self._recheck(session, run.document_id, run.version_id)
                # Supersede first: the one-current-run index is checked at each statement.
                await self._make_current(session, run)
                session.add(run)
                await session.flush()
                session.add_all([c for c in chunks if c.parent_chunk_id is None])
                await session.flush()  # parents before the children that reference them
                session.add_all([c for c in chunks if c.parent_chunk_id is not None])
                await session.flush()
                await jobs.complete_job(session, None, job_id, result_summary=summary)
                record_knowledge_event(
                    session,
                    "chunking.completed",
                    AuditEntity.VERSION,
                    run.version_id,
                    actor_id=None,
                    new_values={"job_id": job_id, **summary, "config_hash": run.config_hash},
                )
                await self._queue_embedding(session, job, run, parameters)
        except IntegrityError:
            existing = await self._existing_run(extraction.id, config.config_hash)
            if existing is None:
                raise
            await self._complete_reused(job_id, existing, parameters)  # a concurrent identical run won
            return
        self.log_event(
            "completed",
            job_id=str(job_id),
            chunking_run_id=str(run.id),
            chunks=run.chunk_count,
            tokens=run.total_tokens,
            duration_ms=duration_ms,
        )

    async def _queue_embedding(
        self, session: AsyncSession, job: IngestionJob, run: KnowledgeChunkingRun, parameters: dict[str, Any]
    ) -> None:
        """``embed=true`` requests: queue an embedding job unless one is already active."""
        if not parameters.get("embed"):
            return
        active = await session.scalar(
            select(IngestionJob.id).where(
                IngestionJob.version_id == run.version_id,
                IngestionJob.job_type == JobType.EMBEDDING.value,
                IngestionJob.status.in_([s.value for s in ACTIVE_JOB_STATUSES]),
            )
        )
        if active is not None:
            return
        await jobs.create_job(
            session,
            None,
            JobType.EMBEDDING,
            source_id=run.source_id,
            document_id=run.document_id,
            version_id=run.version_id,
            priority=job.priority,
            parameters={
                "chunking_run_id": str(run.id),
                "requested_by_job": str(job.id),
                "index": bool(parameters.get("index")),
            },
            initial_status=JobStatus.QUEUED,
            requested_by_id=job.requested_by_id,
        )
