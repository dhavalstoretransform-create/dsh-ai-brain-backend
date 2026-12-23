"""Operator access to processing jobs of one type (Stage 3.6: chunking and embedding).

Shared by the chunking and embedding services: get, list, events and the start / cancel /
retry actions, all requiring ``knowledge.manage``. A job of another type is "not found", so one
endpoint family can never read or control another family's jobs.
"""

import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import (
    ACTIVE_JOB_STATUSES,
    IngestionJob,
    IngestionJobEvent,
    JobStatus,
    JobType,
)
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import AuditEntity
from app.modules.users.permissions import Permissions

JobAction = Literal["start", "cancel", "retry"]
Recheck = Callable[[AsyncSession, IngestionJob], Awaitable[None]]


def require_manage(actor: AuthenticatedUser) -> None:
    if not actor.has_permission(Permissions.KNOWLEDGE_MANAGE):
        raise PermissionDeniedError()


def audit_job(
    session: AsyncSession,
    action: str,
    job: IngestionJob,
    actor: AuthenticatedUser,
    client: ClientInfo | None,
    old_status: str | None = None,
) -> None:
    record_knowledge_event(
        session,
        action,
        AuditEntity.INGESTION_JOB,
        job.id,
        actor_id=actor.id,
        client=client,
        old_values={"status": old_status} if old_status else None,
        new_values={
            "status": job.status,
            "job_type": job.job_type,
            "source_id": job.source_id,
            "version_id": job.version_id,
        },
    )


async def ensure_no_active(
    session: AsyncSession, job_type: JobType, version_id: uuid.UUID, label: str
) -> None:
    active = await session.scalar(
        select(IngestionJob.id).where(
            IngestionJob.version_id == version_id,
            IngestionJob.job_type == job_type.value,
            IngestionJob.status.in_([s.value for s in ACTIVE_JOB_STATUSES]),
        )
    )
    if active is not None:
        raise ConflictError(f"A {label} job for this version is already pending, queued or running.")


async def commit_new_job(session: AsyncSession, label: str) -> None:
    """Commit; the partial unique index turns a concurrent duplicate into 409, never two jobs."""
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError(
            f"A {label} job for this version is already pending, queued or running."
        ) from None


async def get_job(
    session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID, job_type: JobType, label: str
) -> IngestionJob:
    require_manage(actor)
    job = await session.get(IngestionJob, job_id)
    if job is None or job.job_type != job_type:
        raise NotFoundError(f"{label.capitalize()} job not found.")
    return job


async def list_jobs(
    session: AsyncSession,
    actor: AuthenticatedUser,
    job_type: JobType,
    *,
    page: int,
    page_size: int,
    status: JobStatus | None = None,
    source_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> tuple[list[IngestionJob], int]:
    require_manage(actor)
    conditions: list[Any] = [IngestionJob.job_type == job_type.value]
    if status is not None:
        conditions.append(IngestionJob.status == status.value)
    if source_id is not None:
        conditions.append(IngestionJob.source_id == source_id)
    if version_id is not None:
        conditions.append(IngestionJob.version_id == version_id)
    total = await session.scalar(select(func.count()).select_from(IngestionJob).where(*conditions))
    rows = await session.scalars(
        select(IngestionJob)
        .where(*conditions)
        .order_by(IngestionJob.created_at.desc(), IngestionJob.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(rows), total or 0


async def job_events(
    session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID, job_type: JobType, label: str
) -> list[IngestionJobEvent]:
    await get_job(session, actor, job_id, job_type, label)
    rows = await session.scalars(
        select(IngestionJobEvent)
        .where(IngestionJobEvent.job_id == job_id)
        .order_by(IngestionJobEvent.created_at, IngestionJobEvent.id)
        .limit(1000)
    )
    return list(rows)


async def change_job(
    session: AsyncSession,
    actor: AuthenticatedUser,
    job_id: uuid.UUID,
    job_type: JobType,
    label: str,
    action: JobAction,
    *,
    recheck: Recheck | None = None,
    client: ClientInfo | None = None,
) -> IngestionJob:
    """``start``: pending -> queued. ``cancel``: pending/queued/running -> cancelled (a running
    worker loses its lease at its next heartbeat and commits nothing). ``retry``: failed ->
    queued, after re-checking the input; resets the automatic-retry budget."""
    job = await get_job(session, actor, job_id, job_type, label)
    old_status = job.status
    if action == "retry" and recheck is not None:
        await recheck(session, job)
    try:
        if action == "start":
            job = await jobs.queue_job(session, actor, job_id)
        elif action == "cancel":
            job = await jobs.cancel_job(session, actor, job_id)
        else:
            if job.status == JobStatus.FAILED:
                job.retry_count = 0
                await session.flush()
            job = await jobs.retry_job(session, actor, job_id)
            job.retry_count = 0
            job.next_retry_at = None
        audit_job(session, f"{job_type.value}_job.{action}", job, actor, client, old_status)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError(
            f"A {label} job for this version is already pending, queued or running."
        ) from None
    await session.refresh(job)
    return job
