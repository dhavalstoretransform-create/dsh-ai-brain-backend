"""API schemas for Stage 3.7 indexing. Requests forbid unknown fields; responses never include
vectors, payload contents, Qdrant credentials or the Qdrant URL."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class IndexingJobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: bool = True
    priority: int = Field(default=100, ge=0, le=1000)


class CleanupJobCreate(IndexingJobCreate):
    pass


class ReconcileJobCreate(IndexingJobCreate):
    repair: bool = False  # re-write missing / mismatched points (never deletes)
    delete_unexpected: bool = False  # needs knowledge.approve: delete points no run accounts for


class VectorCollectionResponse(BaseModel):
    id: uuid.UUID
    name: str
    space_key: str
    provider: str
    model: str
    model_revision: str | None
    dimensions: int
    distance: str
    normalization: str
    input_version: str
    config_version: int
    status: str
    qdrant_verified_at: datetime | None
    last_reconciled_at: datetime | None
    reconcile_summary: dict[str, Any]
    created_at: datetime


class VectorCollectionPage(BaseModel):
    items: list[VectorCollectionResponse]
    total: int
    page: int
    page_size: int


class VectorCollectionStats(BaseModel):
    """Live figures read from Qdrant, next to what PostgreSQL expects."""

    collection_id: uuid.UUID
    name: str
    exists: bool
    status: str | None
    points_count: int | None
    indexed_vectors_count: int | None
    expected_points: int  # points of verified and superseded runs
    verified_runs: int


class IndexingRunResponse(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    embedding_run_id: uuid.UUID
    chunking_run_id: uuid.UUID
    version_id: uuid.UUID
    collection_id: uuid.UUID
    status: str
    point_count: int
    upserted_count: int
    verified_count: int
    missing_count: int
    failed_count: int
    deleted_count: int
    batch_size: int
    batch_count: int
    retry_count: int
    qdrant_ms: int
    duration_ms: int
    last_error_code: str | None
    started_at: datetime | None
    verified_at: datetime | None
    superseded_at: datetime | None
    deleted_at: datetime | None
    details: dict[str, Any]
    created_at: datetime


class IndexingRunPage(BaseModel):
    items: list[IndexingRunResponse]
    total: int
    page: int
    page_size: int


class VersionActivationResponse(BaseModel):
    document_id: uuid.UUID
    version_id: uuid.UUID
    version_status: str
    document_status: str
    current_version_id: uuid.UUID | None
    superseded_version_id: uuid.UUID | None
