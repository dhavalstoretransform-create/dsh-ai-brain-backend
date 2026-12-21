"""API schemas for knowledge sources and source references.

Request models forbid unknown fields, so protected columns (``status``, ``id``, ``slug`` on
update, ``created_by_id``, timestamps) are rejected with 422 instead of silently ignored.
"""

import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.modules.knowledge.constants import (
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
