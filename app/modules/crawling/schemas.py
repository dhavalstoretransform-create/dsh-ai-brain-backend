"""API schemas for crawl configuration, crawl jobs, job events and discovered pages.

Requests forbid unknown fields. Numeric bounds mirror the database CHECK constraints
(``constants``). Responses never include resolved IP addresses, worker lease internals or page
content.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.modules.crawling import constants as c
from app.modules.crawling.constants import CrawlEventType, CrawlJobStatus, PageStatus, RobotsPolicy

Host = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=253)]
Pattern = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=c.MAX_PATTERN_LENGTH, pattern=r"^/"),
]
UserAgent = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=3,
        max_length=c.MAX_USER_AGENT_LENGTH,
        pattern=r"^[A-Za-z_][A-Za-z0-9_.\-]*(/[A-Za-z0-9_.\-]+)?( [\x20-\x7e]*)?$",
    ),
]


class CrawlConfigUpdate(BaseModel):
    """Full configuration (PUT). Omitted fields take the safe defaults."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    allowed_domains: list[Host] = Field(default_factory=list, max_length=c.MAX_DOMAINS)
    allowed_subdomains: list[Host] = Field(default_factory=list, max_length=c.MAX_DOMAINS)
    max_depth: int = Field(default=c.DEFAULT_MAX_DEPTH, ge=0, le=c.MAX_DEPTH)
    max_pages: int = Field(default=c.DEFAULT_MAX_PAGES, ge=1, le=c.MAX_PAGES)
    requests_per_second: float = Field(
        default=c.DEFAULT_REQUESTS_PER_SECOND, ge=c.MIN_REQUESTS_PER_SECOND, le=c.MAX_REQUESTS_PER_SECOND
    )
    concurrency: int = Field(default=c.DEFAULT_CONCURRENCY, ge=1, le=c.MAX_CONCURRENCY)
    connect_timeout_seconds: float = Field(
        default=c.DEFAULT_CONNECT_TIMEOUT, ge=c.MIN_TIMEOUT_SECONDS, le=c.MAX_CONNECT_TIMEOUT_SECONDS
    )
    read_timeout_seconds: float = Field(
        default=c.DEFAULT_READ_TIMEOUT, ge=c.MIN_TIMEOUT_SECONDS, le=c.MAX_READ_TIMEOUT_SECONDS
    )
    max_response_bytes: int = Field(
        default=c.DEFAULT_MAX_RESPONSE_BYTES, ge=c.MIN_RESPONSE_BYTES, le=c.MAX_RESPONSE_BYTES
    )
    user_agent: UserAgent = c.DEFAULT_USER_AGENT
    sitemap_discovery: bool = True
    robots_policy: RobotsPolicy = RobotsPolicy.RESPECT
    include_patterns: list[Pattern] = Field(default_factory=list, max_length=c.MAX_PATTERNS)
    exclude_patterns: list[Pattern] = Field(default_factory=list, max_length=c.MAX_PATTERNS)


class CrawlConfigResponse(BaseModel):
    source_id: uuid.UUID
    enabled: bool
    allowed_domains: list[str]
    allowed_subdomains: list[str]
    max_depth: int
    max_pages: int
    requests_per_second: float
    concurrency: int
    connect_timeout_seconds: float
    read_timeout_seconds: float
    max_response_bytes: int
    user_agent: str
    sitemap_discovery: bool
    robots_policy: str
    include_patterns: list[str]
    exclude_patterns: list[str]
    created_by_id: uuid.UUID | None
    updated_by_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    source_status: str  # so the caller sees a review reset immediately


class CrawlJobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: bool = False  # also queue it right away


class CrawlJobResponse(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    status: CrawlJobStatus
    config_snapshot: dict[str, Any]
    pages_discovered: int
    pages_fetched: int
    pages_failed: int
    urls_rejected: int
    robots_blocked: int
    bytes_downloaded: int
    started_at: datetime | None
    finished_at: datetime | None
    heartbeat_at: datetime | None
    error_code: str | None
    error_message: str | None
    requested_by_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class CrawlJobPage(BaseModel):
    items: list[CrawlJobResponse]
    total: int
    page: int
    page_size: int


class CrawlJobEventResponse(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    event_type: CrawlEventType
    from_status: str | None
    to_status: str | None
    message: str
    details: dict[str, Any]
    created_at: datetime


class CrawlPageResponse(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    last_job_id: uuid.UUID | None
    url: str
    original_url: str
    parent_url: str | None
    discovery_method: str
    depth: int
    crawl_status: PageStatus
    http_status: int | None
    content_type: str | None
    content_length: int | None
    canonical_url: str | None
    title: str | None
    error_code: str | None
    first_discovered_at: datetime
    last_discovered_at: datetime
    last_fetched_at: datetime | None


class CrawlPageList(BaseModel):
    items: list[CrawlPageResponse]
    total: int
    page: int
    page_size: int


CrawlJobAction = Literal["start", "pause", "resume", "cancel"]
