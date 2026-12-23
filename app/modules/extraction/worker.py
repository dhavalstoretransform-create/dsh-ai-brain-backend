"""Extraction worker: claims ``text_extraction`` jobs from PostgreSQL and extracts text.

Queue: the ``ingestion_jobs`` table (no Redis/Celery). A worker claims one job with
``SELECT … FOR UPDATE SKIP LOCKED`` (queued jobs whose retry time has come, ordered by
priority then age, or running jobs whose lease expired after a crash) and owns it through a
lease (``worker_id`` + ``lease_expires_at``, compared with the database clock).

Per job:

1. Re-check eligibility against live state (a version may have been archived, a source paused).
2. Obtain the input into a private temporary directory:
   * document version: stream the stored object, verifying its size and SHA-256 against the
     version row as it is written (a mismatch is audited as ``version.integrity_failed`` and
     the job fails), then re-run the upload file inspection (type, structure, DOCX archive);
   * website page: fetch with the Stage 3.4 ``SafeFetcher`` under the crawl configuration that
     was frozen into the job (DNS revalidation and IP pinning, domain allowlist, no automatic
     redirects, size and time limits), after checking robots.txt. Only ``text/html`` is read.
3. Reuse: if an identical input was already extracted by the same extractor and normaliser
   versions, the job completes pointing at that result (idempotent reprocessing).
4. Parse in the sandbox child process (``runner.run_sandboxed``) while heartbeats extend the
   lease. Losing the lease (cancelled job, takeover) kills the child and discards the result.
5. Store raw text, normalised text and the metadata document as private objects under
   generated keys, then, in one fenced transaction, insert the ``knowledge_extractions`` row,
   complete the job and audit. If that transaction fails, the stored objects are deleted again,
   but only once the row is confirmed absent (a lost COMMIT acknowledgement may hide a commit).
   A result is reused only while its stored objects are present with their recorded sizes.

Failures are recorded with a stable code. Transient ones (network, storage, crashed child) are
retried automatically with exponential backoff while ``retry_count < max_retries``; permanent
ones (malformed file, robots disallow, integrity failure …) are not.

Never logged: extracted text, document bytes, full URLs with queries, storage keys or paths.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import socket
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import ConflictError
from app.integrations.storage.base import (
    FileStorage,
    ObjectNotFoundError,
    StorageError,
    generate_object_key,
)
from app.modules.crawling import constants as crawl_constants
from app.modules.crawling.constants import RobotsPolicy
from app.modules.crawling.fetcher import (
    FetchError,
    FetchLimits,
    SafeFetcher,
    TransportFactory,
    _default_transport,
)
from app.modules.crawling.links import is_html
from app.modules.crawling.models import WebsiteCrawlConfig
from app.modules.crawling.robots import RobotsCache, origin_of, rules_from_response
from app.modules.crawling.scope import CrawlScope, ScopeRejected
from app.modules.extraction.extractors import get_extractor
from app.modules.extraction.models import InputKind, KnowledgeExtraction
from app.modules.extraction.normalize import NORMALIZER_VERSION
from app.modules.extraction.quality import QUALITY_VERSION
from app.modules.extraction.runner import SandboxLimits, run_sandboxed
from app.modules.extraction.service import check_version_eligible
from app.modules.extraction.types import (
    ExtractionContext,
    ExtractionFailed,
    ExtractionLimits,
    ExtractionStatus,
    InputFormat,
)
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import IngestionJob, JobEventType, JobStatus, JobType
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import AuditEntity, IngestionMethod, SourceType
from app.modules.knowledge.constants import SourceStatus as KnowledgeSourceStatus
from app.modules.knowledge.file_validation import FileFormat, FileInspector, FileRejectedError
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeDocumentVersion, KnowledgeSource
from app.modules.knowledge.url_validation import UrlValidator

logger = logging.getLogger("app.extractor")

STORAGE_PREFIX = "extractions"
DEFAULT_LEASE_SECONDS = 300
MAX_LEASE_RECOVERIES = 3
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600
RETRYABLE_FETCH_CODES = frozenset({"timeout", "connect_error", "http_error", "dns_failed"})
_CHUNK = 64 * 1024
T = TypeVar("T")

SandboxRunner = Callable[[Path, ExtractionContext, SandboxLimits], Awaitable[dict[str, Any]]]


class LeaseLost(Exception):
    pass


class JobFailure(Exception):
    """Stop processing a job with a stable code (``retryable``: transient, retry automatically)."""

    def __init__(self, code: str, message: str = "", *, retryable: bool = False):
        super().__init__(code)
        self.code = code[:64]
        self.message = message or code
        self.retryable = retryable


def default_worker_id() -> str:
    return f"{socket.gethostname()[:60]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def log_event(event: str, **fields: Any) -> None:
    """Structured operational log line: identifiers and codes only, never content."""
    logger.info(event, extra={"extraction_event": event, **fields})


@dataclass(slots=True)
class _Input:
    kind: InputKind
    format: InputFormat
    path: Path
    sha256: str
    size: int
    source_id: uuid.UUID
    document_id: uuid.UUID | None = None
    version_id: uuid.UUID | None = None
    page_id: uuid.UUID | None = None
    content_type: str | None = None
    source_url: str | None = None
    http_status: int | None = None
    fetched_at: datetime | None = None
    http_headers: dict[str, str] = field(default_factory=dict)
    scope: CrawlScope | None = None


@dataclass(slots=True)
class _Stored:
    key: str
    sha256: str
    size: int


class ExtractionWorker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        storage: FileStorage,
        validator: UrlValidator,
        *,
        worker_id: str | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        sandbox: SandboxLimits | None = None,
        limits: ExtractionLimits | None = None,
        transport_factory: TransportFactory = _default_transport,
        run_sandbox: SandboxRunner = run_sandboxed,
        robots_cache: RobotsCache | None = None,
        heartbeat_seconds: float | None = None,
        retry_base_seconds: float = RETRY_BASE_SECONDS,
    ):
        self._sessions = session_factory
        self._storage = storage
        self._validator = validator
        self.worker_id = (worker_id or default_worker_id())[:100]
        self._lease = timedelta(seconds=lease_seconds)
        self._sandbox = sandbox or SandboxLimits()
        self._limits = limits or ExtractionLimits()
        self._transport_factory = transport_factory
        self._run_sandbox = run_sandbox
        self._robots_cache = robots_cache or RobotsCache()
        self._heartbeat = heartbeat_seconds or max(lease_seconds / 3, 1.0)
        self._retry_base = retry_base_seconds

    # --- Claiming and fencing -------------------------------------------------------------

    async def claim(self) -> uuid.UUID | None:
        async with self._sessions() as session, session.begin():
            job = (
                await session.execute(
                    select(IngestionJob)
                    .where(
                        IngestionJob.job_type == JobType.TEXT_EXTRACTION.value,
                        (
                            (IngestionJob.status == JobStatus.QUEUED.value)
                            & (
                                IngestionJob.next_retry_at.is_(None)
                                | (IngestionJob.next_retry_at <= func.now())
                            )
                        )
                        | (
                            (IngestionJob.status == JobStatus.RUNNING.value)
                            & (
                                IngestionJob.lease_expires_at.is_(None)
                                | (IngestionJob.lease_expires_at < func.now())
                            )
                        ),
                    )
                    .order_by(IngestionJob.priority, IngestionJob.created_at, IngestionJob.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if job is None:
                return None
            if job.status == JobStatus.RUNNING:
                recoveries = int((job.result_summary or {}).get("lease_recoveries", 0)) + 1
                job.result_summary = {**(job.result_summary or {}), "lease_recoveries": recoveries}
                jobs._event(
                    session,
                    job,
                    JobEventType.WARNING,
                    message="lease expired; job taken over",
                    details={"lease_recoveries": recoveries},
                )
                if recoveries > MAX_LEASE_RECOVERIES:
                    job.lease_expires_at = None
                    await jobs.fail_job(
                        session,
                        None,
                        job.id,
                        error_code="lease_recovery_limit",
                        error_message="The job was abandoned by workers too many times.",
                    )
                    log_event("extraction.lease_recovery_limit", job_id=str(job.id))
                    return None
                job.worker_id = self.worker_id
            else:
                await jobs.start_job(session, None, job.id, worker_id=self.worker_id)
            job.lease_expires_at = await session.scalar(select(func.now() + self._lease))
            job.heartbeat_at = await session.scalar(select(func.now()))
            return job.id

    async def _checkpoint(self, session: AsyncSession, job_id: uuid.UUID) -> IngestionJob:
        """Lock the job, prove ownership (running, mine, unexpired lease), extend the lease."""
        job = (
            await session.execute(
                select(IngestionJob)
                .where(IngestionJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        owns = await session.scalar(
            select(
                (IngestionJob.status == JobStatus.RUNNING.value)
                & (IngestionJob.worker_id == self.worker_id)
                & (IngestionJob.lease_expires_at > func.now())
            ).where(IngestionJob.id == job_id)
        )
        if job is None or not owns:
            raise LeaseLost()
        job.lease_expires_at = await session.scalar(select(func.now() + self._lease))
        job.heartbeat_at = await session.scalar(select(func.now()))
        return job

    async def _hold(self, job_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, job_id)

    async def _with_heartbeat(self, job_id: uuid.UUID, work: Awaitable[T]) -> T:
        """Await ``work`` while extending the lease; cancel it if the lease is lost."""
        task = asyncio.ensure_future(work)
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=self._heartbeat)
                if done:
                    return task.result()
                await self._hold(job_id)
        except BaseException:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise

    # --- Entry points ---------------------------------------------------------------------

    async def run_once(self) -> uuid.UUID | None:
        job_id = await self.claim()
        if job_id is not None:
            await self.run_job(job_id)
        return job_id

    async def run_forever(self, *, poll_seconds: float, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                job_id = await self.run_once()
            except Exception:
                logger.exception("extraction.loop_error")
                job_id = None
            if job_id is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)

    async def run_job(self, job_id: uuid.UUID) -> None:
        log_event("extraction.job_started", job_id=str(job_id))
        try:
            with tempfile.TemporaryDirectory(prefix="dsh-extract-in-") as workdir:
                await self._process(job_id, Path(workdir))
        except LeaseLost:
            log_event("extraction.lease_lost", job_id=str(job_id))
        except JobFailure as failure:
            await self._fail(job_id, failure)
        except Exception:
            logger.exception("extraction.worker_error", extra={"job_id": str(job_id)})
            await self._fail(job_id, JobFailure("worker_error", "Unexpected worker error.", retryable=True))

    # --- Processing -----------------------------------------------------------------------

    async def _process(self, job_id: uuid.UUID, workdir: Path) -> None:
        async with self._sessions() as session:
            job = await session.get(IngestionJob, job_id)
            if job is None:
                return
            parameters = dict(job.parameters or {})
            version_id, page_id, source_id = job.version_id, job.page_id, job.source_id
        if version_id is not None:
            item = await self._with_heartbeat(job_id, self._version_input(version_id, workdir))
        elif page_id is not None and source_id is not None:
            item = await self._with_heartbeat(
                job_id, self._page_input(job_id, source_id, page_id, parameters, workdir)
            )
        else:
            raise JobFailure("invalid_job", "The job has no extractable input.")

        extractor = get_extractor(item.format)
        reused = await self._reusable(item, extractor.format.value, extractor.version)
        if reused is not None:
            await self._verify_stored_result(reused)
            await self._complete_reused(job_id, item, reused)
            return

        context = ExtractionContext(
            format=item.format,
            input_sha256=item.sha256,
            input_size=item.size,
            content_type=item.content_type,
            source_url=item.source_url,
            http_headers=item.http_headers,
            limits=self._limits,
        )
        try:
            outcome = await self._with_heartbeat(job_id, self._run_sandbox(item.path, context, self._sandbox))
        except ExtractionFailed as exc:
            await self._record_failed_extraction(job_id, item, extractor, exc)
            return
        await self._store_and_complete(job_id, item, outcome)

    async def _version_input(self, version_id: uuid.UUID, workdir: Path) -> _Input:
        async with self._sessions() as session:
            version = await session.get(KnowledgeDocumentVersion, version_id)
            document = await session.get(KnowledgeDocument, version.document_id) if version else None
            source = await session.get(KnowledgeSource, document.source_id) if document else None
            if version is None or document is None or source is None:
                raise JobFailure("input_not_found", "The document version no longer exists.")
            try:
                fmt = check_version_eligible(source, document, version)
            except ConflictError as exc:  # the version is no longer eligible
                raise JobFailure("input_not_eligible", exc.message[:200]) from None
            key, expected_size, expected_sha = (
                version.storage_key,
                version.file_size_bytes,
                version.content_hash,
            )
            ids = (source.id, document.id, version.id)
        assert key is not None and expected_size is not None
        path = workdir / f"input.{fmt.value}"
        digest = hashlib.sha256()
        size = 0
        try:
            info = await self._storage.get_metadata(key)
            if info is None:
                await self._integrity_failed(ids[2], missing=True)
                raise JobFailure("integrity_failed", "The stored file is missing.")
            if info.size == expected_size:
                with path.open("wb") as handle:
                    async for chunk in self._storage.get_object(key):
                        size += len(chunk)
                        if size > expected_size:  # never write more than the recorded size
                            break
                        digest.update(chunk)
                        handle.write(chunk)
        except JobFailure:
            raise
        except ObjectNotFoundError:
            await self._integrity_failed(ids[2], missing=True)
            raise JobFailure("integrity_failed", "The stored file is missing.") from None
        except (OSError, StorageError) as exc:
            raise JobFailure("storage_error", "The stored file could not be read.", retryable=True) from exc
        # Integrity first: a tampered file is reported as such, never as a content problem.
        if info.size != expected_size or size != expected_size or digest.hexdigest() != expected_sha:
            await self._integrity_failed(ids[2], missing=False)
            raise JobFailure("integrity_failed", "The stored file does not match its recorded checksum.")
        # Then the Stage 3.3 upload inspection again (type, text rules, DOCX archive checks).
        inspector = FileInspector(FileFormat(fmt.value))
        try:
            with path.open("rb") as handle:
                while chunk := handle.read(_CHUNK):
                    inspector.feed(chunk)
            inspector.finish(path, size)
        except FileRejectedError as exc:
            raise JobFailure("file_rejected", f"The stored file failed inspection ({exc.reason}).") from None
        return _Input(
            kind=InputKind.DOCUMENT_VERSION,
            format=fmt,
            path=path,
            sha256=expected_sha,
            size=size,
            source_id=ids[0],
            document_id=ids[1],
            version_id=ids[2],
            content_type=None,
        )

    async def _integrity_failed(self, version_id: uuid.UUID, *, missing: bool) -> None:
        async with self._sessions() as session, session.begin():
            record_knowledge_event(
                session,
                "version.integrity_failed",
                AuditEntity.VERSION,
                version_id,
                actor_id=None,
                new_values={"missing": missing, "context": "extraction"},
            )

    async def _ensure_page_source(self, session: AsyncSession, source_id: uuid.UUID) -> None:
        source = await session.get(KnowledgeSource, source_id)
        config = await session.get(WebsiteCrawlConfig, source_id)
        if (
            source is None
            or source.status != KnowledgeSourceStatus.ACTIVE
            or source.source_type != SourceType.WEBSITE
            or source.ingestion_method != IngestionMethod.WEB_CRAWL
        ):
            raise JobFailure("source_not_crawlable", "The source is no longer an active website source.")
        if config is None or not config.enabled:
            raise JobFailure("crawl_disabled", "Crawling is disabled for the source.")

    async def _page_input(
        self,
        job_id: uuid.UUID,
        source_id: uuid.UUID,
        page_id: uuid.UUID,
        parameters: dict[str, Any],
        workdir: Path,
    ) -> _Input:
        async with self._sessions() as session:
            await self._ensure_page_source(session, source_id)
        snap = parameters.get("config") or {}
        url = parameters.get("url")
        if not snap or not url:
            raise JobFailure("invalid_job", "The job has no frozen crawl configuration.")
        scope = CrawlScope.from_snapshot(snap)
        try:
            url = scope.check(url)
        except ScopeRejected as exc:
            raise JobFailure(f"url_{exc.reason}", "The page is outside the crawl scope.") from None
        limits = FetchLimits(
            connect_timeout=float(snap["connect_timeout_seconds"]),
            read_timeout=float(snap["read_timeout_seconds"]),
            max_bytes=int(snap["max_response_bytes"]),
        )
        user_agent = snap["user_agent"]
        fetcher = SafeFetcher(
            self._validator,
            scope,
            user_agent=user_agent,
            limits=limits,
            transport_factory=self._transport_factory,
        )
        policy = RobotsPolicy(snap["robots_policy"])
        origin = origin_of(url)
        cache_key = f"{origin}|{user_agent}|{policy.value}"
        rules = self._robots_cache.get(cache_key)
        if rules is None:
            try:
                robots = await fetcher.fetch(
                    f"{origin}/robots.txt", accept="text/plain", max_bytes=crawl_constants.ROBOTS_MAX_BYTES
                )
                rules = rules_from_response(robots.status, robots.body, policy=policy, user_agent=user_agent)
            except FetchError as exc:
                rules = rules_from_response(
                    None, None, policy=policy, user_agent=user_agent, error_code=exc.code
                )
            self._robots_cache.put(cache_key, rules)
        if not rules.allowed(url):
            raise JobFailure("robots_disallowed", "robots.txt does not allow fetching this page.")
        await self._hold(job_id)
        fetched_at = datetime.now(UTC)
        try:
            result = await fetcher.fetch(url, read_body=is_html, accept="text/html")
        except FetchError as exc:
            raise JobFailure(
                f"fetch_{exc.code}",
                "The page could not be fetched.",
                retryable=exc.code in RETRYABLE_FETCH_CODES,
            ) from None
        if result.status in (429, 503) or result.status >= 500:
            raise JobFailure(f"http_{result.status}", "The site is temporarily unavailable.", retryable=True)
        if result.status != 200:
            raise JobFailure(f"http_{result.status}", "The page did not return HTTP 200.")
        media_type = (result.content_type or "").split(";")[0].strip().lower()
        if media_type != "text/html" or result.body is None:
            raise JobFailure("unsupported_content_type", "Only text/html pages are extracted.")
        final_url = url
        if result.redirects:
            try:
                final_url = scope.check(result.url)
            except ScopeRejected:
                raise JobFailure(
                    "redirect_out_of_scope", "The page redirected outside the crawl scope."
                ) from None
        path = workdir / "input.html"
        path.write_bytes(result.body)
        return _Input(
            kind=InputKind.WEBSITE_PAGE,
            format=InputFormat.HTML,
            path=path,
            sha256=hashlib.sha256(result.body).hexdigest(),
            size=len(result.body),
            source_id=source_id,
            page_id=page_id,
            content_type=(result.content_type or "")[:127] or None,
            source_url=final_url,
            http_status=result.status,
            fetched_at=fetched_at,
            http_headers=dict(result.headers),
            scope=scope,
        )

    # --- Results --------------------------------------------------------------------------

    async def _reusable(self, item: _Input, extractor: str, version: str) -> uuid.UUID | None:
        target = (
            KnowledgeExtraction.version_id == item.version_id
            if item.version_id is not None
            else KnowledgeExtraction.page_id == item.page_id
        )
        async with self._sessions() as session:
            return await session.scalar(
                select(KnowledgeExtraction.id).where(
                    target,
                    KnowledgeExtraction.input_sha256 == item.sha256,
                    KnowledgeExtraction.extractor == extractor,
                    KnowledgeExtraction.extractor_version == version,
                    KnowledgeExtraction.normalizer_version == NORMALIZER_VERSION,
                    KnowledgeExtraction.status != ExtractionStatus.FAILED.value,
                )
            )

    def _audit_target(self, item: _Input) -> tuple[AuditEntity, uuid.UUID]:
        if item.version_id is not None:
            return AuditEntity.VERSION, item.version_id
        return AuditEntity.SOURCE, item.source_id

    async def _recheck_eligible(self, session: AsyncSession, item: _Input) -> None:
        """Final transaction guard: the input must still be eligible when the result is saved."""
        if item.version_id is not None:
            version = await session.get(KnowledgeDocumentVersion, item.version_id, populate_existing=True)
            document = await session.get(KnowledgeDocument, item.document_id, populate_existing=True)
            source = await session.get(KnowledgeSource, item.source_id, populate_existing=True)
            if version is None or document is None or source is None:
                raise JobFailure("input_not_found", "The document version no longer exists.")
            try:
                check_version_eligible(source, document, version)
            except ConflictError:
                raise JobFailure("input_not_eligible", "The version is no longer eligible.") from None
        else:
            await self._ensure_page_source(session, item.source_id)

    async def _complete_reused(self, job_id: uuid.UUID, item: _Input, extraction_id: uuid.UUID) -> None:
        async with self._sessions() as session, session.begin():
            await self._checkpoint(session, job_id)
            await self._recheck_eligible(session, item)
            await jobs.complete_job(
                session,
                None,
                job_id,
                result_summary={
                    "extraction_id": str(extraction_id),
                    "reused": True,
                    "input_sha256": item.sha256,
                },
            )
            entity, entity_id = self._audit_target(item)
            record_knowledge_event(
                session,
                "extraction.reused",
                entity,
                entity_id,
                actor_id=None,
                new_values={"job_id": job_id, "extraction_id": extraction_id},
            )
        log_event("extraction.reused", job_id=str(job_id), extraction_id=str(extraction_id))

    def _base_row(self, job_id: uuid.UUID, item: _Input) -> dict[str, Any]:
        return {
            "job_id": job_id,
            "source_id": item.source_id,
            "document_id": item.document_id,
            "version_id": item.version_id,
            "page_id": item.page_id,
            "input_kind": item.kind.value,
            "input_format": item.format.value,
            "input_sha256": item.sha256,
            "input_size": item.size,
            "content_type": item.content_type,
            "source_url": item.source_url,
            "http_status": item.http_status,
            "fetched_at": item.fetched_at,
            "normalizer_version": NORMALIZER_VERSION,
            "quality_version": QUALITY_VERSION,
        }

    async def _record_failed_extraction(
        self, job_id: uuid.UUID, item: _Input, extractor: Any, exc: ExtractionFailed
    ) -> None:
        """The extractor refused or failed on the input: record the attempt, fail the job."""
        failure = JobFailure(exc.code, exc.message, retryable=exc.retryable)
        row = KnowledgeExtraction(
            **self._base_row(job_id, item),
            extractor=extractor.format.value,
            extractor_version=extractor.version,
            engine=extractor.engine[:64],
            status=ExtractionStatus.FAILED.value,
            error_code=exc.code[:64],
            error_message=exc.message[:500],
            quality={"warnings": [{"code": exc.code, "severity": "error", "message": exc.message[:500]}]},
        )
        await self._fail(job_id, failure, extraction=row, item=item)

    async def _put_text(self, owner: uuid.UUID, workdir: Path, name: str, data: bytes, ext: str) -> _Stored:
        path = workdir / name
        path.write_bytes(data)
        key = generate_object_key(STORAGE_PREFIX, owner, ext)
        content_type = "application/json" if ext == "json" else "text/plain; charset=utf-8"
        await self._storage.put_object(key, path, content_type=content_type)
        path.unlink(missing_ok=True)
        return _Stored(key=key, sha256=hashlib.sha256(data).hexdigest(), size=len(data))

    async def _store_and_complete(self, job_id: uuid.UUID, item: _Input, outcome: dict[str, Any]) -> None:
        metadata = dict(outcome.get("metadata") or {})
        warnings = list((outcome.get("quality") or {}).get("warnings") or [])
        canonical = metadata.get("canonical_url")
        if canonical and item.scope is not None:
            try:
                metadata["canonical_url"] = item.scope.check(canonical)
            except ScopeRejected:
                metadata.pop("canonical_url", None)
                warnings.append(
                    {
                        "code": "canonical_out_of_scope",
                        "severity": "info",
                        "message": "Canonical URL ignored.",
                    }
                )
        quality = {**(outcome.get("quality") or {}), "warnings": warnings}
        document = {
            "provenance": {
                **{
                    k: (str(v) if isinstance(v, (uuid.UUID, datetime)) else v)
                    for k, v in self._base_row(job_id, item).items()
                },
                "extractor": outcome["extractor"],
                "extractor_version": outcome["extractor_version"],
                "engine": outcome["engine"],
                "extracted_at": outcome["extracted_at"],
            },
            "metadata": metadata,
            "report": outcome.get("report") or {},
            "normalized": outcome.get("normalized") or {},
            "quality": quality,
            "sections": outcome.get("sections") or [],
        }
        owner = item.version_id or item.page_id
        assert owner is not None
        stored: list[_Stored] = []
        with tempfile.TemporaryDirectory(prefix="dsh-extract-out-") as out:
            outdir = Path(out)
            try:
                raw = await self._put_text(
                    owner, outdir, "raw.txt", outcome["raw_text"].encode("utf-8"), "txt"
                )
                stored.append(raw)
                norm = await self._put_text(
                    owner, outdir, "normalized.txt", outcome["normalized_text"].encode("utf-8"), "txt"
                )
                stored.append(norm)
                meta_bytes = json.dumps(document, ensure_ascii=False, sort_keys=True).encode("utf-8")
                meta = await self._put_text(owner, outdir, "metadata.json", meta_bytes, "json")
                stored.append(meta)
            except OSError as exc:
                await self._discard(stored)
                raise JobFailure(
                    "storage_error", "The extraction output could not be stored.", retryable=True
                ) from exc
            except BaseException:
                await self._discard(stored)
                raise
        normalized = outcome.get("normalized") or {}
        row = KnowledgeExtraction(
            id=uuid.uuid4(),  # known before the commit, to tell whether a failed commit landed
            **self._base_row(job_id, item),
            extractor=str(outcome["extractor"])[:32],
            extractor_version=str(outcome["extractor_version"])[:16],
            engine=str(outcome["engine"])[:64],
            status=outcome["status"],
            storage_provider=self._storage.provider,
            raw_text_key=raw.key,
            raw_text_sha256=raw.sha256,
            raw_text_bytes=raw.size,
            normalized_text_key=norm.key,
            normalized_text_sha256=norm.sha256,
            normalized_text_bytes=norm.size,
            metadata_key=meta.key,
            metadata_sha256=meta.sha256,
            metadata_bytes=meta.size,
            char_count=int(normalized.get("char_count") or 0),
            word_count=int(normalized.get("word_count") or 0),
            page_count=outcome.get("page_count"),
            title=(metadata.get("title") or None) and str(metadata["title"])[:500],
            language=(metadata.get("language") or None) and str(metadata["language"])[:35],
            metadata_=metadata,
            quality=quality,
            extracted_at=datetime.fromisoformat(outcome["extracted_at"]),
        )
        try:
            async with self._sessions() as session, session.begin():
                await self._checkpoint(session, job_id)
                await self._recheck_eligible(session, item)
                session.add(row)
                await session.flush()
                summary = {
                    "extraction_id": str(row.id),
                    "status": row.status,
                    "char_count": row.char_count,
                    "warnings": [w["code"] for w in warnings][:50],
                    "has_errors": bool(quality.get("has_errors")),
                }
                await jobs.complete_job(session, None, job_id, result_summary=summary)
                entity, entity_id = self._audit_target(item)
                record_knowledge_event(
                    session,
                    "extraction.completed",
                    entity,
                    entity_id,
                    actor_id=None,
                    new_values={"job_id": job_id, **summary, "input_sha256": item.sha256},
                )
        except IntegrityError:
            await self._discard(stored)
            reused = await self._reusable(item, row.extractor, row.extractor_version)
            if reused is None:
                raise
            await self._verify_stored_result(reused)
            await self._complete_reused(job_id, item, reused)  # a concurrent identical result won
            return
        except BaseException:
            await self._discard_unless_committed(row.id, stored)
            raise
        log_event(
            "extraction.completed",
            job_id=str(job_id),
            extraction_id=str(row.id),
            status=row.status,
            chars=row.char_count,
            warnings=len(warnings),
        )

    async def _verify_stored_result(self, extraction_id: uuid.UUID) -> None:
        """Reuse only a result whose stored objects are all still present with their recorded
        sizes (checksums are verified again on every read). A damaged result is never handed out
        as "reused": the job fails permanently with ``stored_result_missing`` so it is visible."""
        async with self._sessions() as session:
            row = await session.get(KnowledgeExtraction, extraction_id)
        if row is None:  # pragma: no cover - rows are append-only and never deleted
            raise JobFailure("stored_result_missing", "The reusable result no longer exists.")
        expected = [
            (row.raw_text_key, row.raw_text_bytes),
            (row.normalized_text_key, row.normalized_text_bytes),
            (row.metadata_key, row.metadata_bytes),
        ]
        try:
            for key, size in expected:
                if key is None:
                    continue
                info = await self._storage.get_metadata(key)
                if info is None or info.size != size:
                    log_event("extraction.stored_result_missing", extraction_id=str(extraction_id))
                    raise JobFailure(
                        "stored_result_missing",
                        "The stored result for this input is missing or damaged.",
                    )
        except (OSError, StorageError) as exc:
            raise JobFailure(
                "storage_error", "The stored result could not be checked.", retryable=True
            ) from exc

    async def _discard_unless_committed(self, extraction_id: uuid.UUID | None, stored: list[_Stored]) -> None:
        """Clean up after a failed completion transaction, but never on a guess.

        The error may arrive after PostgreSQL already committed (the connection dropped or the
        task was cancelled while waiting for the COMMIT acknowledgement). Deleting the objects
        then would leave a committed row pointing at nothing. So the objects are deleted only
        once the row is confirmed absent; if that cannot be checked they are kept (an orphaned
        object is harmless, a broken result is not)."""
        if extraction_id is not None:
            try:
                async with self._sessions() as session:
                    committed = await session.scalar(
                        select(func.count())
                        .select_from(KnowledgeExtraction)
                        .where(KnowledgeExtraction.id == extraction_id)
                    )
            except Exception:  # any doubt means keep the objects
                logger.warning(
                    "extraction.cleanup_skipped",
                    exc_info=True,
                    extra={"extraction_event": "extraction.cleanup_skipped", "reason": "unknown"},
                )
                return
            if committed:
                log_event("extraction.cleanup_skipped", reason="committed", extraction_id=str(extraction_id))
                return
        await self._discard(stored)

    async def _discard(self, stored: list[_Stored]) -> None:
        for item in stored:
            try:
                await self._storage.delete_object(item.key)
            except Exception:
                logger.exception("extraction.cleanup_failed")

    async def _fail(
        self,
        job_id: uuid.UUID,
        failure: JobFailure,
        *,
        extraction: KnowledgeExtraction | None = None,
        item: _Input | None = None,
    ) -> None:
        try:
            async with self._sessions() as session, session.begin():
                job = await self._checkpoint(session, job_id)
                if extraction is not None:
                    session.add(extraction)
                    await session.flush()
                await jobs.fail_job(
                    session, None, job_id, error_code=failure.code, error_message=failure.message
                )
                retried = False
                if failure.retryable and job.retry_count < job.max_retries:
                    delay = min(self._retry_base * (2**job.retry_count), RETRY_MAX_SECONDS)
                    await jobs.retry_job(session, None, job_id, delay=timedelta(seconds=delay))
                    retried = True
                if item is not None:
                    entity, entity_id = self._audit_target(item)
                    record_knowledge_event(
                        session,
                        "extraction.failed",
                        entity,
                        entity_id,
                        actor_id=None,
                        new_values={
                            "job_id": job_id,
                            "error_code": failure.code,
                            "extraction_id": extraction.id if extraction is not None else None,
                            "retry_scheduled": retried,
                        },
                    )
        except LeaseLost:
            log_event("extraction.lease_lost", job_id=str(job_id))
            return
        log_event("extraction.job_failed", job_id=str(job_id), code=failure.code, retry_scheduled=retried)
