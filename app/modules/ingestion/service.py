"""Ingestion job tracking: create jobs, move them through their statuses, record events.

Job bookkeeping. Stage 3.5 adds the text extraction worker (``app.modules.extraction``), which
uses these functions with ``actor=None``; jobs may start ``pending`` and carry a lease. Creating a
job needs ``knowledge.manage``; status updates come from the trusted worker (``actor=None``)
or from a knowledge manager. A job for a version is only accepted once the version is approved.

Messages and details are operator-facing: they are truncated and must never contain
extracted document text, credentials or raw provider responses.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, InvalidInputError, NotFoundError, PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.ingestion.models import (
    JOB_TRANSITIONS,
    IngestionJob,
    IngestionJobEvent,
    JobEventType,
    JobStatus,
    JobType,
)
from app.modules.knowledge.audit import redact
from app.modules.knowledge.constants import ApprovalStatus
from app.modules.knowledge.models import KnowledgeDocumentVersion
from app.modules.users.permissions import Permissions

_MAX_MESSAGE = 1000


def _check_actor(actor: AuthenticatedUser | None) -> uuid.UUID | None:
    if actor is None:
        return None  # trusted ingestion worker
    if not actor.has_permission(Permissions.KNOWLEDGE_MANAGE):
        raise PermissionDeniedError()
    return actor.id


def _event(
    session: AsyncSession,
    job: IngestionJob,
    event_type: JobEventType,
    *,
    from_status: str | None = None,
    to_status: str | None = None,
    message: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    session.add(
        IngestionJobEvent(
            job_id=job.id,
            event_type=event_type.value,
            from_status=from_status,
            to_status=to_status,
            message=message[:_MAX_MESSAGE],
            details=redact(details) or {},
        )
    )


async def _locked_job(session: AsyncSession, job_id: uuid.UUID) -> IngestionJob:
    # populate_existing: the session may already hold this job from an earlier unlocked read.
    # Without it SQLAlchemy keeps that stale copy, and a transition would be checked against a
    # status another transaction has since changed (e.g. cancelling a job that just succeeded).
    job = (
        await session.execute(
            select(IngestionJob)
            .where(IngestionJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if job is None:
        raise NotFoundError()
    return job


def _move(session: AsyncSession, job: IngestionJob, target: JobStatus, message: str = "") -> None:
    if target not in JOB_TRANSITIONS[JobStatus(job.status)]:
        raise ConflictError(f"A job cannot move from '{job.status}' to '{target.value}'.")
    previous, job.status = job.status, target.value
    if previous == JobStatus.RUNNING and target != JobStatus.RUNNING:
        job.lease_expires_at = None  # the worker's lease ends with the run (worker_id is kept)
    event = JobEventType.STATUS_CHANGED
    _event(session, job, event, from_status=previous, to_status=job.status, message=message)


async def create_job(
    session: AsyncSession,
    actor: AuthenticatedUser | None,
    job_type: JobType,
    *,
    source_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    page_id: uuid.UUID | None = None,
    collection_id: uuid.UUID | None = None,
    priority: int = 100,
    max_retries: int = 3,
    parameters: dict[str, Any] | None = None,
    initial_status: JobStatus = JobStatus.QUEUED,
    requested_by_id: uuid.UUID | None = None,
) -> IngestionJob:
    """``actor=None`` only for the trusted worker chaining a follow-up job (Stage 3.6: an
    embedding job after chunking); it is then attributed to ``requested_by_id``."""
    if actor is not None and not actor.has_permission(Permissions.KNOWLEDGE_MANAGE):
        raise PermissionDeniedError()
    if source_id is None and document_id is None and version_id is None and collection_id is None:
        raise InvalidInputError("target", "A job needs a source, document, version or collection.")
    if page_id is not None and source_id is None:
        raise InvalidInputError("target", "A page job needs its source.")
    if initial_status not in (JobStatus.PENDING, JobStatus.QUEUED):
        raise InvalidInputError("status", "A job starts as pending or queued.")
    if version_id is not None:
        version = await session.get(KnowledgeDocumentVersion, version_id)
        if version is None:
            raise NotFoundError()
        if version.approval_status != ApprovalStatus.APPROVED:
            raise ConflictError("Only an approved version can be ingested.")
        document_id = document_id or version.document_id
    job = IngestionJob(
        job_type=job_type.value,
        source_id=source_id,
        document_id=document_id,
        version_id=version_id,
        page_id=page_id,
        collection_id=collection_id,
        status=initial_status.value,
        priority=priority,
        max_retries=max_retries,
        parameters=redact(parameters) or {},
        requested_by_id=actor.id if actor is not None else requested_by_id,
    )
    session.add(job)
    await session.flush()
    _event(session, job, JobEventType.CREATED, to_status=initial_status.value)
    await session.flush()
    return job


async def start_job(
    session: AsyncSession, actor: AuthenticatedUser | None, job_id: uuid.UUID, *, worker_id: str | None = None
) -> IngestionJob:
    _check_actor(actor)
    job = await _locked_job(session, job_id)
    _move(session, job, JobStatus.RUNNING)
    job.started_at = datetime.now(UTC)
    job.finished_at = None
    job.worker_id = worker_id[:100] if worker_id else None
    await session.flush()
    return job


async def report_progress(
    session: AsyncSession, actor: AuthenticatedUser | None, job_id: uuid.UUID, percent: int, message: str = ""
) -> IngestionJob:
    _check_actor(actor)
    if not 0 <= percent <= 100:
        raise InvalidInputError("percent", "Progress must be between 0 and 100.")
    job = await _locked_job(session, job_id)
    if job.status != JobStatus.RUNNING:
        raise ConflictError("Progress can only be reported for a running job.")
    job.progress_percent = percent
    _event(session, job, JobEventType.PROGRESS, message=message, details={"percent": percent})
    await session.flush()
    return job


async def complete_job(
    session: AsyncSession,
    actor: AuthenticatedUser | None,
    job_id: uuid.UUID,
    *,
    result_summary: dict[str, Any] | None = None,
) -> IngestionJob:
    _check_actor(actor)
    job = await _locked_job(session, job_id)
    _move(session, job, JobStatus.SUCCEEDED)
    job.finished_at = datetime.now(UTC)
    job.progress_percent = 100
    job.result_summary = redact(result_summary) or {}
    await session.flush()
    return job


async def fail_job(
    session: AsyncSession,
    actor: AuthenticatedUser | None,
    job_id: uuid.UUID,
    *,
    error_code: str,
    error_message: str = "",
) -> IngestionJob:
    _check_actor(actor)
    if not error_code:
        raise InvalidInputError("error_code", "An error code is required.")
    job = await _locked_job(session, job_id)
    _move(session, job, JobStatus.FAILED, message=error_code)
    job.finished_at = datetime.now(UTC)
    job.error_code = error_code[:64]
    job.error_message = error_message[:_MAX_MESSAGE] or None
    _event(session, job, JobEventType.ERROR, message=error_message, details={"error_code": job.error_code})
    await session.flush()
    return job


async def retry_job(
    session: AsyncSession,
    actor: AuthenticatedUser | None,
    job_id: uuid.UUID,
    *,
    delay: timedelta = timedelta(0),
) -> IngestionJob:
    """Queue a failed job again, while ``retry_count < max_retries``."""
    _check_actor(actor)
    job = await _locked_job(session, job_id)
    if job.status != JobStatus.FAILED:
        raise ConflictError("Only a failed job can be retried.")
    if job.retry_count >= job.max_retries:
        raise ConflictError("The job has no retries left.")
    job.retry_count += 1
    job.next_retry_at = datetime.now(UTC) + delay
    _event(
        session,
        job,
        JobEventType.RETRY_SCHEDULED,
        details={"retry": job.retry_count, "max_retries": job.max_retries},
    )
    _move(session, job, JobStatus.QUEUED)
    job.started_at = None
    job.finished_at = None
    job.progress_percent = 0
    await session.flush()
    return job


async def queue_job(session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID) -> IngestionJob:
    """Release a pending job to the workers (pending -> queued)."""
    if not actor.has_permission(Permissions.KNOWLEDGE_MANAGE):
        raise PermissionDeniedError()
    job = await _locked_job(session, job_id)
    _move(session, job, JobStatus.QUEUED)
    await session.flush()
    return job


async def cancel_job(session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID) -> IngestionJob:
    if not actor.has_permission(Permissions.KNOWLEDGE_MANAGE):
        raise PermissionDeniedError()
    job = await _locked_job(session, job_id)
    _move(session, job, JobStatus.CANCELLED)
    job.finished_at = datetime.now(UTC)
    await session.flush()
    return job


async def job_events(session: AsyncSession, job_id: uuid.UUID) -> list[IngestionJobEvent]:
    rows = await session.execute(
        select(IngestionJobEvent)
        .where(IngestionJobEvent.job_id == job_id)
        .order_by(IngestionJobEvent.created_at, IngestionJobEvent.id)
    )
    return list(rows.scalars())
