"""Shared machinery for PostgreSQL-backed job workers (extraction, chunking, embedding).

Queue: the ``ingestion_jobs`` table (no Redis/Celery). A worker claims one job of its type with
``SELECT … FOR UPDATE SKIP LOCKED``: queued jobs whose retry time has come, ordered by priority
then age, or running jobs whose lease expired after a crash. It then owns the job through a
lease (``worker_id`` + ``lease_expires_at``, compared with the database clock).

Fencing: every write that completes or fails a job first calls ``_checkpoint`` in the same
transaction. It locks the job row (refreshing any stale copy), proves ownership (status
running, same worker, unexpired lease) and extends the lease; otherwise ``LeaseLost`` is raised
and the transaction writes nothing. A worker that lost its job (cancelled, taken over after its
lease expired) therefore can never complete it, fail it or record a result.

Subclasses implement ``_process(job_id)`` and raise ``JobFailure`` with a stable code.
Transient failures are retried with exponential backoff while ``retry_count < max_retries``.
"""

import asyncio
import contextlib
import logging
import os
import socket
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, ClassVar, TypeVar

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import IngestionJob, JobEventType, JobStatus, JobType

DEFAULT_LEASE_SECONDS = 300
MAX_LEASE_RECOVERIES = 3
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600
T = TypeVar("T")

FailureHook = Callable[[AsyncSession, IngestionJob, bool], Awaitable[None]]


class LeaseLost(Exception):
    """This worker no longer owns the job (cancelled, taken over or expired)."""


class JobFailure(Exception):
    """Stop processing a job with a stable code (``retryable``: transient, retry automatically)."""

    def __init__(self, code: str, message: str = "", *, retryable: bool = False):
        super().__init__(code)
        self.code = code[:64]
        self.message = message or code
        self.retryable = retryable


def default_worker_id() -> str:
    return f"{socket.gethostname()[:60]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class LeasedJobWorker:
    """Claim, lease, heartbeat, fence and retry jobs of one ``job_type``."""

    job_type: ClassVar[JobType]
    event_prefix: ClassVar[str]  # structured log event names: "<prefix>.job_started" …
    logger: ClassVar[logging.Logger]

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        worker_id: str | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        heartbeat_seconds: float | None = None,
        retry_base_seconds: float = RETRY_BASE_SECONDS,
    ):
        self._sessions = session_factory
        self.worker_id = (worker_id or default_worker_id())[:100]
        self._lease = timedelta(seconds=lease_seconds)
        self._heartbeat = heartbeat_seconds or max(lease_seconds / 3, 1.0)
        self._retry_base = retry_base_seconds

    def log_event(self, event: str, **fields: Any) -> None:
        """Structured operational log line: identifiers, codes and counts only, never content."""
        name = f"{self.event_prefix}.{event}"
        self.logger.info(name, extra={f"{self.event_prefix}_event": name, **fields})

    # --- Claiming and fencing -------------------------------------------------------------

    async def claim(self) -> uuid.UUID | None:
        async with self._sessions() as session, session.begin():
            job = (
                await session.execute(
                    select(IngestionJob)
                    .where(
                        IngestionJob.job_type == self.job_type.value,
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
                    self.log_event("lease_recovery_limit", job_id=str(job.id))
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
                self.logger.exception(f"{self.event_prefix}.loop_error")
                job_id = None
            if job_id is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=poll_seconds)

    async def run_job(self, job_id: uuid.UUID) -> None:
        self.log_event("job_started", job_id=str(job_id))
        try:
            await self._process(job_id)
        except LeaseLost:
            self.log_event("lease_lost", job_id=str(job_id))
        except JobFailure as failure:
            await self._fail(job_id, failure)
        except Exception:
            self.logger.exception(f"{self.event_prefix}.worker_error", extra={"job_id": str(job_id)})
            await self._fail(job_id, JobFailure("worker_error", "Unexpected worker error.", retryable=True))

    async def _process(self, job_id: uuid.UUID) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    async def _fail(self, job_id: uuid.UUID, failure: JobFailure, *, hook: FailureHook | None = None) -> None:
        """Fail the job (fenced), schedule a retry for transient failures, then run ``hook``
        (extra rows or audit) in the same transaction."""
        try:
            async with self._sessions() as session, session.begin():
                job = await self._checkpoint(session, job_id)
                await jobs.fail_job(
                    session, None, job_id, error_code=failure.code, error_message=failure.message
                )
                retried = False
                if failure.retryable and job.retry_count < job.max_retries:
                    delay = min(self._retry_base * (2**job.retry_count), RETRY_MAX_SECONDS)
                    await jobs.retry_job(session, None, job_id, delay=timedelta(seconds=delay))
                    retried = True
                if hook is not None:
                    await hook(session, job, retried)
        except LeaseLost:
            self.log_event("lease_lost", job_id=str(job_id))
            return
        self.log_event("job_failed", job_id=str(job_id), code=failure.code, retry_scheduled=retried)
