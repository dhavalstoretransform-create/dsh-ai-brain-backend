"""API schemas for knowledge sources and source references.

Request models forbid unknown fields, so protected columns (``status``, ``id``, ``slug`` on
update, ``created_by_id``, timestamps) are rejected with 422 instead of silently ignored.
"""

import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.modules.knowledge.constants import (
    DocumentType,
    IngestionMethod,
    ReferencePlatform,
    ReferenceType,
    SensitivityLevel,
    SourceStatus,
    SourceType,
    TrustLevel,
)

MAX_METADATA_BYTES = 8192
MAX_REASON_LENGTH = 500  # audit values are truncated beyond 500 characters; never lose a reason

SourceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Slug = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=2, max_length=100, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$"
    ),
]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=5000)]
Url = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
ExternalId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_REASON_LENGTH)]


def _check_metadata(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return value
    encoded = json.dumps(value, ensure_ascii=False)
    if len(encoded.encode()) > MAX_METADATA_BYTES:
        raise ValueError(f"metadata must be at most {MAX_METADATA_BYTES} bytes as JSON")
    if any(not 0 < len(key) <= 64 for key in value):
        raise ValueError("metadata keys must be 1-64 characters")
    return value


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Sources ------------------------------------------------------------------------------------


class SourceCreate(_Request):
    name: SourceName
    slug: Slug | None = None  # derived from the name when omitted
    source_type: SourceType
    description: Description = ""
    base_url: Url | None = None
    trust_level: TrustLevel
    ingestion_method: IngestionMethod
    sensitivity_level: SensitivityLevel = SensitivityLevel.INTERNAL
    canonical_source_id: uuid.UUID | None = None
    owner_user_id: uuid.UUID | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def check_metadata(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return _check_metadata(value)


class SourceUpdate(_Request):
    """Every field optional; an explicit ``null`` clears a nullable field. Status is not here."""

    name: SourceName | None = None
    description: Description | None = None
    base_url: Url | None = None
    trust_level: TrustLevel | None = None
    ingestion_method: IngestionMethod | None = None
    sensitivity_level: SensitivityLevel | None = None
    canonical_source_id: uuid.UUID | None = None
    owner_user_id: uuid.UUID | None = None
    metadata: dict[str, Any] | None = None  # replaces the whole object

    @field_validator("metadata")
    @classmethod
    def check_metadata(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return _check_metadata(value)


class SourceStatusChange(_Request):
    status: SourceStatus
    reason: Reason = ""


class SourceSummary(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    source_type: str
    base_url: str | None
    status: str
    trust_level: str
    sensitivity_level: str
    canonical_source_id: uuid.UUID | None
    updated_at: datetime


class SourceDetail(SourceSummary):
    description: str
    ingestion_method: str
    owner_user_id: uuid.UUID | None
    created_by_id: uuid.UUID | None
    updated_by_id: uuid.UUID | None
    metadata: dict[str, Any]
    created_at: datetime


class SourcePage(BaseModel):
    items: list[SourceSummary]
    total: int
    page: int
    page_size: int


SourceSort = Literal["created_at", "updated_at", "name"]
SortOrder = Literal["asc", "desc"]


class UrlCheck(BaseModel):
    check: str
    passed: bool
    message: str


class SourceValidationResponse(BaseModel):
    source_id: uuid.UUID
    url: str | None
    normalized_url: str | None
    valid: bool
    checks: list[UrlCheck]
    resolved_addresses: list[str]
    fetch_performed: bool
    checked_at: datetime


# --- References ---------------------------------------------------------------------------------


class ReferenceCreate(_Request):
    reference_url: Url
    platform: ReferencePlatform
    reference_type: ReferenceType
    external_id: ExternalId | None = None
    document_id: uuid.UUID | None = None
    is_canonical: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def check_metadata(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return _check_metadata(value)


class ReferenceResponse(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    document_id: uuid.UUID | None
    reference_url: str
    platform: str
    reference_type: str
    external_id: str | None
    is_canonical: bool
    verification_status: str
    created_at: datetime


class ReferencePage(BaseModel):
    items: list[ReferenceResponse]
    total: int
    page: int
    page_size: int


# --- Documents (Stage 3.3) ----------------------------------------------------------------------

DocumentTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
# English-only platform (Stage 3.8.2, D2): "en" or any "en-*" tag (en-US, en-GB, en-001,
# en-Latn-US), stored as sent, at most 16 characters (the column width). Others: 422.
Language = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=16, pattern=r"^en(-[A-Za-z0-9]{1,8})*$")
]
ChangeSummary = Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_REASON_LENGTH)]


class DocumentCreate(_Request):
    source_id: uuid.UUID
    title: DocumentTitle
    document_type: DocumentType
    external_id: ExternalId | None = None
    canonical_url: Url | None = None
    language: Language = "en"
    sensitivity_level: SensitivityLevel = SensitivityLevel.INTERNAL
    published_at: AwareDatetime | None = None
    parent_document_id: uuid.UUID | None = None
    owner_user_id: uuid.UUID | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def check_metadata(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return _check_metadata(value)


class DocumentUpdate(_Request):
    """Descriptive metadata only. ``source_id``, ``status``, versions and timestamps are protected."""

    title: DocumentTitle | None = None
    document_type: DocumentType | None = None
    external_id: ExternalId | None = None
    canonical_url: Url | None = None
    language: Language | None = None
    sensitivity_level: SensitivityLevel | None = None
    published_at: AwareDatetime | None = None
    owner_user_id: uuid.UUID | None = None
    metadata: dict[str, Any] | None = None  # replaces the whole object

    @field_validator("metadata")
    @classmethod
    def check_metadata(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return _check_metadata(value)


class DocumentSummary(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    title: str
    document_type: str
    status: str
    sensitivity_level: str
    current_version_id: uuid.UUID | None
    external_id: str | None
    canonical_url: str | None
    updated_at: datetime


class DocumentDetail(DocumentSummary):
    parent_document_id: uuid.UUID | None
    language: str
    published_at: datetime | None
    archived_at: datetime | None
    owner_user_id: uuid.UUID | None
    created_by_id: uuid.UUID | None
    updated_by_id: uuid.UUID | None
    metadata: dict[str, Any]
    created_at: datetime


class DocumentPage(BaseModel):
    items: list[DocumentSummary]
    total: int
    page: int
    page_size: int


DocumentSort = Literal["created_at", "updated_at", "title"]


class VersionResponse(BaseModel):
    """A stored version. Storage provider and object key are internal and never returned."""

    id: uuid.UUID
    document_id: uuid.UUID
    version_number: int
    status: str
    approval_status: str
    content_hash: str
    has_file: bool
    mime_type: str | None
    file_size_bytes: int | None
    original_filename: str | None
    change_summary: str
    scan_status: str
    warnings: list[str]
    created_by_id: uuid.UUID | None
    created_at: datetime
    approved_at: datetime | None
    approved_by_id: uuid.UUID | None
    activated_at: datetime | None
    superseded_at: datetime | None
    archived_at: datetime | None


class VersionPage(BaseModel):
    items: list[VersionResponse]
    total: int
    page: int
    page_size: int


class UploadResponse(BaseModel):
    version: VersionResponse
    # Other documents that already hold identical bytes. Reported, never merged automatically.
    same_content_document_ids: list[uuid.UUID]


class VersionSubmit(_Request):
    comment: Reason = ""


class VersionDecision(_Request):
    decision: Literal["approved", "rejected", "changes_requested"]
    comment: Reason = ""


class ApprovalEntry(BaseModel):
    id: uuid.UUID
    status: str
    actor_id: uuid.UUID | None
    comment: str
    created_at: datetime
