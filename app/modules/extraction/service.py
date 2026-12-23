"""Extraction jobs and results (Stage 3.5): request, control, list, read.

* Every function requires ``knowledge.manage`` (the endpoints check too). Extracted text is
  pre-approval working material, so plain ``knowledge.read`` is not enough.
* Requests only write database rows (a ``text_extraction`` ingestion job and audit entries);
  the separate worker process (``python -m app.workers.extractor``) does the work.
* Only eligible inputs enter processing:
  - a document version that is approved (``approval_status``), not archived, rejected or
    superseded, has a stored file of a supported format, in a document that is not archived,
    of a source that is not rejected or archived;
  - a discovered page (``crawl_status = fetched``, HTML or unknown type) of an active website
    source whose crawl configuration is enabled. The crawl configuration is frozen into the job.
* One active extraction job per version and per page (partial unique indexes): a repeated
  submission gets 409 instead of a duplicate job.
* Nothing here approves, activates, chunks, embeds or indexes anything, and a version's
  ``status`` is not changed: extraction state lives in jobs and ``knowledge_extractions``.
"""

import hashlib
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client import ClientInfo
from app.core.exceptions import AppError, ConflictError, NotFoundError, PermissionDeniedError
from app.integrations.storage.base import FileStorage, ObjectNotFoundError
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.crawling.constants import PageStatus
from app.modules.crawling.links import is_html
from app.modules.crawling.models import WebsiteCrawlPage
from app.modules.crawling.service import ensure_crawlable, snapshot
from app.modules.extraction.models import InputKind, KnowledgeExtraction
from app.modules.extraction.schemas import (
    ExtractionJobAction,
    ExtractionJobEventResponse,
    ExtractionJobPage,
    ExtractionJobResponse,
    ExtractionPage,
    ExtractionResponse,
    TextKind,
)
from app.modules.extraction.types import InputFormat
from app.modules.ingestion import service as jobs
from app.modules.ingestion.models import IngestionJob, IngestionJobEvent, JobStatus, JobType
from app.modules.knowledge.audit import record_knowledge_event
from app.modules.knowledge.constants import (
    ApprovalStatus,
    AuditEntity,
    DocumentStatus,
    SourceStatus,
    VersionStatus,
)
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeDocumentVersion, KnowledgeSource
from app.modules.users.permissions import Permissions

INELIGIBLE_VERSION_STATUSES = frozenset(
    {VersionStatus.ARCHIVED, VersionStatus.REJECTED, VersionStatus.SUPERSEDED}
)
INELIGIBLE_SOURCE_STATUSES = frozenset({SourceStatus.REJECTED, SourceStatus.ARCHIVED})
MIME_FORMATS = {
    "application/pdf": InputFormat.PDF,
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": InputFormat.DOCX,
    "text/plain": InputFormat.TXT,
}
TEXT_MEDIA_TYPES = {
    "raw": "text/plain; charset=utf-8",
    "normalized": "text/plain; charset=utf-8",
    "metadata": "application/json",
}


class ExtractionIntegrityError(AppError):
    status_code = 500
    code = "file_integrity_error"
    message = "The stored extraction failed its integrity check and was not returned."


def _require(actor: AuthenticatedUser) -> None:
    if not actor.has_permission(Permissions.KNOWLEDGE_MANAGE):
        raise PermissionDeniedError()


def version_format(version: KnowledgeDocumentVersion) -> InputFormat | None:
    detected = (version.metadata_ or {}).get("detected_format")
    if detected in (InputFormat.PDF, InputFormat.DOCX, InputFormat.TXT):
        return InputFormat(detected)
    return MIME_FORMATS.get(version.mime_type or "")


def check_version_eligible(
    source: KnowledgeSource, document: KnowledgeDocument, version: KnowledgeDocumentVersion
) -> InputFormat:
    """Raise ``ConflictError`` unless the version may be processed; return its format."""
    if version.approval_status != ApprovalStatus.APPROVED:
        raise ConflictError("Only an approved version can be extracted.")
    if version.status in INELIGIBLE_VERSION_STATUSES:
        raise ConflictError("Archived, rejected or superseded versions are not extracted.")
    if document.status == DocumentStatus.ARCHIVED:
        raise ConflictError("The document is archived.")
    if source.status in INELIGIBLE_SOURCE_STATUSES:
        raise ConflictError("The source is rejected or archived.")
    if version.storage_key is None or version.file_size_bytes is None:
        raise ConflictError("This version has no stored file.")
    fmt = version_format(version)
    if fmt is None:
        raise ConflictError("This file format is not supported for extraction.")
    return fmt


def to_job_response(job: IngestionJob) -> ExtractionJobResponse:
    kind = InputKind.WEBSITE_PAGE if job.page_id is not None else InputKind.DOCUMENT_VERSION
    data = {name: getattr(job, name) for name in ExtractionJobResponse.model_fields if name != "input_kind"}
    return ExtractionJobResponse(input_kind=kind, **data)


def to_extraction_response(row: KnowledgeExtraction) -> ExtractionResponse:
    return ExtractionResponse.model_validate(row, from_attributes=True)


def _audit_job(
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
            "page_id": job.page_id,
        },
    )


async def _commit_new_job(session: AsyncSession) -> None:
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError(
            "An extraction job for this input is already pending, queued or running."
        ) from None


async def _existing_active(session: AsyncSession, **target: uuid.UUID) -> None:
    ((column, value),) = target.items()
    active = await session.scalar(
        select(IngestionJob.id).where(
            getattr(IngestionJob, column) == value,
            IngestionJob.job_type == JobType.TEXT_EXTRACTION.value,
            IngestionJob.status.in_(
                [JobStatus.PENDING.value, JobStatus.QUEUED.value, JobStatus.RUNNING.value]
            ),
        )
    )
    if active is not None:
        raise ConflictError("An extraction job for this input is already pending, queued or running.")


# --- Requests -----------------------------------------------------------------------------------


async def request_version_extraction(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    start: bool = True,
    priority: int = 100,
    client: ClientInfo | None = None,
) -> IngestionJob:
    _require(actor)
    document = (
        await session.execute(
            select(KnowledgeDocument).where(KnowledgeDocument.id == document_id).with_for_update()
        )
    ).scalar_one_or_none()
    if document is None:
        raise NotFoundError("Knowledge document not found.")
    version = await session.get(KnowledgeDocumentVersion, version_id)
    if version is None or version.document_id != document_id:  # never reach another document's version
        raise NotFoundError("Document version not found.")
    source = await session.get(KnowledgeSource, document.source_id)
    if source is None:  # pragma: no cover - FK guarantees it
        raise NotFoundError()
    fmt = check_version_eligible(source, document, version)
    await _existing_active(session, version_id=version_id)
    job = await jobs.create_job(
        session,
        actor,
        JobType.TEXT_EXTRACTION,
        source_id=source.id,
        document_id=document_id,
        version_id=version_id,
        priority=priority,
        parameters={"input_kind": InputKind.DOCUMENT_VERSION.value, "format": fmt.value},
        initial_status=JobStatus.QUEUED if start else JobStatus.PENDING,
    )
    _audit_job(session, "extraction_job.created", job, actor, client)
    await _commit_new_job(session)
    await session.refresh(job)
    return job


async def request_page_extraction(
    session: AsyncSession,
    actor: AuthenticatedUser,
    source_id: uuid.UUID,
    page_id: uuid.UUID,
    *,
    start: bool = True,
    priority: int = 100,
    client: ClientInfo | None = None,
) -> IngestionJob:
    _require(actor)
    source = (
        await session.execute(
            select(KnowledgeSource).where(KnowledgeSource.id == source_id).with_for_update()
        )
    ).scalar_one_or_none()
    if source is None:
        raise NotFoundError("Knowledge source not found.")
    page = await session.get(WebsiteCrawlPage, page_id)
    if page is None or page.source_id != source_id:  # never reach another source's page
        raise NotFoundError("Crawl page not found.")
    config = await ensure_crawlable(session, source)
    if page.crawl_status != PageStatus.FETCHED:
        raise ConflictError("Only pages that were fetched successfully can be extracted.")
    if page.content_type and not is_html(page.content_type):
        raise ConflictError("Only HTML pages can be extracted.")
    await _existing_active(session, page_id=page_id)
    job = await jobs.create_job(
        session,
        actor,
        JobType.TEXT_EXTRACTION,
        source_id=source_id,
        page_id=page_id,
        priority=priority,
        parameters={
            "input_kind": InputKind.WEBSITE_PAGE.value,
            "format": InputFormat.HTML.value,
            "url": page.url,
            "config": snapshot(source, config),
        },
        initial_status=JobStatus.QUEUED if start else JobStatus.PENDING,
    )
    _audit_job(session, "extraction_job.created", job, actor, client)
    await _commit_new_job(session)
    await session.refresh(job)
    return job


# --- Jobs ---------------------------------------------------------------------------------------


async def get_job(session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID) -> IngestionJob:
    _require(actor)
    job = await session.get(IngestionJob, job_id)
    if job is None or job.job_type != JobType.TEXT_EXTRACTION:
        raise NotFoundError("Extraction job not found.")
    return job


async def list_jobs(
    session: AsyncSession,
    actor: AuthenticatedUser,
    *,
    page: int,
    page_size: int,
    status: JobStatus | None = None,
    source_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    page_id: uuid.UUID | None = None,
) -> ExtractionJobPage:
    _require(actor)
    conditions: list[Any] = [IngestionJob.job_type == JobType.TEXT_EXTRACTION.value]
    if status is not None:
        conditions.append(IngestionJob.status == status.value)
    if source_id is not None:
        conditions.append(IngestionJob.source_id == source_id)
    if version_id is not None:
        conditions.append(IngestionJob.version_id == version_id)
    if page_id is not None:
        conditions.append(IngestionJob.page_id == page_id)
    total = await session.scalar(select(func.count()).select_from(IngestionJob).where(*conditions))
    rows = await session.scalars(
        select(IngestionJob)
        .where(*conditions)
        .order_by(IngestionJob.created_at.desc(), IngestionJob.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return ExtractionJobPage(
        items=[to_job_response(j) for j in rows], total=total or 0, page=page, page_size=page_size
    )


async def job_events(
    session: AsyncSession, actor: AuthenticatedUser, job_id: uuid.UUID
) -> list[ExtractionJobEventResponse]:
    await get_job(session, actor, job_id)
    rows = await session.scalars(
        select(IngestionJobEvent)
        .where(IngestionJobEvent.job_id == job_id)
        .order_by(IngestionJobEvent.created_at, IngestionJobEvent.id)
        .limit(1000)
    )
    return [ExtractionJobEventResponse.model_validate(e, from_attributes=True) for e in rows]


async def change_job(
    session: AsyncSession,
    actor: AuthenticatedUser,
    job_id: uuid.UUID,
    action: ExtractionJobAction,
    *,
    client: ClientInfo | None = None,
) -> IngestionJob:
    """Operator actions on an extraction job.

    * ``start``: pending -> queued.
    * ``cancel``: pending/queued/running -> cancelled; a running worker loses its lease at its
      next heartbeat or checkpoint, kills the sandbox and discards its result.
    * ``retry``: failed -> queued. The input must still be eligible. A manual retry resets the
      automatic-retry budget (the job events keep the full history).
    """
    job = await get_job(session, actor, job_id)
    old_status = job.status
    if action == "retry" and job.version_id is not None:
        await _recheck_version(session, job)
    elif action == "retry" and job.page_id is not None and job.source_id is not None:
        source = await session.get(KnowledgeSource, job.source_id)
        if source is not None:
            await ensure_crawlable(session, source)
    try:
        if action == "start":
            job = await jobs.queue_job(session, actor, job_id)
        elif action == "cancel":
            job = await jobs.cancel_job(session, actor, job_id)
        else:
            # A manual retry gives the job a fresh automatic-retry budget (the events keep history).
            if job.status == JobStatus.FAILED:
                job.retry_count = 0
                await session.flush()
            job = await jobs.retry_job(session, actor, job_id)
            job.retry_count = 0
            job.next_retry_at = None
        _audit_job(session, f"extraction_job.{action}", job, actor, client, old_status)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError(
            "An extraction job for this input is already pending, queued or running."
        ) from None
    await session.refresh(job)
    return job


async def _recheck_version(session: AsyncSession, job: IngestionJob) -> None:
    version = await session.get(KnowledgeDocumentVersion, job.version_id)
    document = await session.get(KnowledgeDocument, job.document_id)
    if version is None or document is None:
        raise NotFoundError()
    source = await session.get(KnowledgeSource, document.source_id)
    if source is None:  # pragma: no cover
        raise NotFoundError()
    check_version_eligible(source, document, version)


# --- Results ------------------------------------------------------------------------------------


async def list_extractions(
    session: AsyncSession,
    actor: AuthenticatedUser,
    *,
    page: int,
    page_size: int,
    source_id: uuid.UUID | None = None,
    document_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    page_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    status: str | None = None,
) -> ExtractionPage:
    _require(actor)
    conditions: list[Any] = []
    for column, value in (
        (KnowledgeExtraction.source_id, source_id),
        (KnowledgeExtraction.document_id, document_id),
        (KnowledgeExtraction.version_id, version_id),
        (KnowledgeExtraction.page_id, page_id),
        (KnowledgeExtraction.job_id, job_id),
        (KnowledgeExtraction.status, status),
    ):
        if value is not None:
            conditions.append(column == value)
    total = await session.scalar(select(func.count()).select_from(KnowledgeExtraction).where(*conditions))
    rows = await session.scalars(
        select(KnowledgeExtraction)
        .where(*conditions)
        .order_by(KnowledgeExtraction.created_at.desc(), KnowledgeExtraction.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return ExtractionPage(
        items=[to_extraction_response(r) for r in rows], total=total or 0, page=page, page_size=page_size
    )


async def get_extraction(
    session: AsyncSession, actor: AuthenticatedUser, extraction_id: uuid.UUID
) -> KnowledgeExtraction:
    _require(actor)
    row = await session.get(KnowledgeExtraction, extraction_id)
    if row is None:
        raise NotFoundError("Extraction not found.")
    return row


async def load_verified(storage: FileStorage, key: str, expected_sha: str, expected_size: int) -> bytes:
    """Read a stored object fully and verify its size and SHA-256 before returning anything.
    Never reads past the recorded size. Raises ``ObjectNotFoundError`` or
    ``ExtractionIntegrityError``. Shared with the Stage 3.6 chunking worker."""
    info = await storage.get_metadata(key)
    if info is None:
        raise ObjectNotFoundError()
    data = bytearray()
    if info.size == expected_size:
        async for chunk in storage.get_object(key):
            data += chunk
            if len(data) > expected_size:
                break
    if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_sha:
        raise ExtractionIntegrityError()
    return bytes(data)


def output_ref(row: KnowledgeExtraction, kind: TextKind) -> tuple[str | None, str | None, int | None]:
    return _output(row, kind)


def _output(row: KnowledgeExtraction, kind: TextKind) -> tuple[str | None, str | None, int | None]:
    if kind == "raw":
        return row.raw_text_key, row.raw_text_sha256, row.raw_text_bytes
    if kind == "normalized":
        return row.normalized_text_key, row.normalized_text_sha256, row.normalized_text_bytes
    return row.metadata_key, row.metadata_sha256, row.metadata_bytes


async def read_extraction_output(
    session: AsyncSession,
    actor: AuthenticatedUser,
    extraction_id: uuid.UUID,
    kind: TextKind,
    storage: FileStorage,
    *,
    client: ClientInfo | None = None,
) -> tuple[KnowledgeExtraction, bytes]:
    """Read one stored output, verified against its recorded size and SHA-256, and audit it.

    The bytes are verified in memory before anything is returned, so a tampered object is never
    served (outputs are bounded by ``EXTRACTION_MAX_TEXT_CHARS``).
    """
    row = await get_extraction(session, actor, extraction_id)
    key, expected_sha, expected_size = _output(row, kind)
    if key is None or expected_sha is None or expected_size is None:
        raise NotFoundError("This extraction has no stored output.")
    entity, entity_id = (
        (AuditEntity.VERSION, row.version_id) if row.version_id else (AuditEntity.SOURCE, row.source_id)
    )
    try:
        data = await load_verified(storage, key, expected_sha, expected_size)
    except (ObjectNotFoundError, ExtractionIntegrityError) as exc:
        missing = isinstance(exc, ObjectNotFoundError)
        record_knowledge_event(
            session,
            "extraction.integrity_failed",
            entity,
            entity_id,
            actor_id=actor.id,
            client=client,
            new_values={"extraction_id": row.id, "kind": kind, "missing": missing},
        )
        await session.commit()
        raise
    record_knowledge_event(
        session,
        "extraction.output_downloaded",
        entity,
        entity_id,
        actor_id=actor.id,
        client=client,
        new_values={"extraction_id": row.id, "kind": kind, "sha256": expected_sha},
    )
    await session.commit()
    return row, data
