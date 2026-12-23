"""API schemas for extraction jobs and extraction results (Stage 3.5).

Requests forbid unknown fields. Responses never include storage keys, storage provider,
filesystem paths, worker host names or extracted text: text is only returned by the dedicated,
audited text endpoint, as an attachment.
"""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.modules.extraction.models import InputKind
from app.modules.extraction.types import ExtractionStatus, InputFormat
from app.modules.ingestion.models import JobEventType, JobStatus


class ExtractionJobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: bool = True  # queue right away; False leaves the job 'pending' until started
    priority: int = Field(default=100, ge=0, le=1000)


class ExtractionJobResponse(BaseModel):
    id: uuid.UUID
    job_type: str
    status: JobStatus
    input_kind: InputKind
    source_id: uuid.UUID | None
    document_id: uuid.UUID | None
    version_id: uuid.UUID | None
    page_id: uuid.UUID | None
    priority: int
    progress_percent: int
    retry_count: int
    max_retries: int
    next_retry_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    heartbeat_at: datetime | None
    error_code: str | None
    error_message: str | None
    result_summary: dict[str, Any]
    requested_by_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class ExtractionJobPage(BaseModel):
    items: list[ExtractionJobResponse]
    total: int
    page: int
    page_size: int


class ExtractionJobEventResponse(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    event_type: JobEventType
    from_status: str | None
    to_status: str | None
    message: str
    details: dict[str, Any]
    created_at: datetime


ExtractionJobAction = Literal["start", "cancel", "retry"]
TextKind = Literal["raw", "normalized", "metadata"]


class ExtractionResponse(BaseModel):
    """Provenance and summary of one extraction (no text, no storage keys)."""

    id: uuid.UUID
    job_id: uuid.UUID
    source_id: uuid.UUID
    document_id: uuid.UUID | None
    version_id: uuid.UUID | None
    page_id: uuid.UUID | None
    input_kind: InputKind
    input_format: InputFormat
    input_sha256: str
    input_size: int
    content_type: str | None
    source_url: str | None
    http_status: int | None
    fetched_at: datetime | None
    extractor: str
    extractor_version: str
    engine: str
    normalizer_version: str
    quality_version: str
    status: ExtractionStatus
    error_code: str | None
    error_message: str | None
    raw_text_sha256: str | None
    raw_text_bytes: int | None
    normalized_text_sha256: str | None
    normalized_text_bytes: int | None
    metadata_sha256: str | None
    metadata_bytes: int | None
    char_count: int
    word_count: int
    page_count: int | None
    title: str | None
    language: str | None
    metadata: dict[str, Any] = Field(validation_alias="metadata_")
    quality: dict[str, Any]
    extracted_at: datetime | None
    created_at: datetime


class ExtractionPage(BaseModel):
    items: list[ExtractionResponse]
    total: int
    page: int
    page_size: int
