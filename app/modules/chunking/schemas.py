"""API schemas for chunking and embedding jobs and their results (Stage 3.6).

Requests forbid unknown fields. Responses never include vectors, storage keys, worker host
names or provider credentials. Chunk text is returned only by the chunk listing of a run, to
``knowledge.manage`` holders, for review.
"""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.modules.ingestion.models import JobEventType, JobStatus


class ChunkingJobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: bool = True  # queue right away; False leaves the job 'pending' until started
    priority: int = Field(default=100, ge=0, le=1000)
    embed: bool = False  # queue an embedding job when chunking succeeds
    index: bool = False  # Stage 3.7: with embed, queue Qdrant indexing when embedding succeeds


class EmbeddingJobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: bool = True
    priority: int = Field(default=100, ge=0, le=1000)
    index: bool = False  # Stage 3.7: queue Qdrant indexing when embedding succeeds


class ProcessingJobResponse(BaseModel):
    id: uuid.UUID
    job_type: str
    status: JobStatus
    source_id: uuid.UUID | None
    document_id: uuid.UUID | None
    version_id: uuid.UUID | None
    collection_id: uuid.UUID | None = None  # Stage 3.7 reconciliation jobs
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
    parameters: dict[str, Any]
    result_summary: dict[str, Any]
    requested_by_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class ProcessingJobPage(BaseModel):
    items: list[ProcessingJobResponse]
    total: int
    page: int
    page_size: int


class JobEventResponse(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    event_type: JobEventType
    from_status: str | None
    to_status: str | None
    message: str
    details: dict[str, Any]
    created_at: datetime


class ChunkingRunResponse(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    source_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    extraction_id: uuid.UUID
    status: str
    strategy: str
    strategy_version: str
    tokenizer: str
    config: dict[str, Any]
    config_hash: str
    chunk_count: int
    embeddable_count: int
    parent_count: int
    total_tokens: int
    offsets_reliable: bool
    warnings: list[str]
    duration_ms: int
    superseded_at: datetime | None
    created_at: datetime


class ChunkingRunPage(BaseModel):
    items: list[ChunkingRunResponse]
    total: int
    page: int
    page_size: int


class ChunkResponse(BaseModel):
    id: uuid.UUID
    chunking_run_id: uuid.UUID
    version_id: uuid.UUID
    chunk_index: int
    chunk_type: str
    parent_chunk_id: uuid.UUID | None
    content: str
    content_hash: str
    token_count: int
    char_start: int | None
    char_end: int | None
    page_start: int | None
    page_end: int | None
    heading_path: list[str]
    indexing_status: str
    metadata: dict[str, Any] = Field(validation_alias="metadata_")


class ChunkPage(BaseModel):
    items: list[ChunkResponse]
    total: int
    page: int
    page_size: int


class EmbeddingRunResponse(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    chunking_run_id: uuid.UUID
    version_id: uuid.UUID
    status: str
    provider: str
    model: str
    dimensions: int
    space_key: str
    input_version: str
    model_revision: str | None
    tokenizer: str
    normalization: str
    chunk_count: int
    embedded_count: int
    reused_count: int
    input_tokens: int
    provider_tokens: int | None
    request_count: int
    retry_count: int
    failed_batch_count: int
    estimated_cost: float | None
    duration_ms: int
    usage: dict[str, Any]
    superseded_at: datetime | None
    created_at: datetime


class EmbeddingRunPage(BaseModel):
    items: list[EmbeddingRunResponse]
    total: int
    page: int
    page_size: int
