"""ORM models: website crawl configuration, crawl jobs, job events and discovered pages.

* ``WebsiteCrawlConfig``: 1:1 with a ``knowledge_sources`` row (the source stays the registry;
  this only adds crawl settings). Bounds are CHECK constraints, so even a direct SQL write cannot
  make a crawl unbounded.
* ``WebsiteCrawlJob``: one crawl run. At most one active (pending/queued/running/paused) job per
  source (partial unique index). ``config_snapshot`` freezes the settings for the run.
* ``WebsiteCrawlJobEvent``: append-only operational history (``kms_append_only`` trigger).
* ``WebsiteCrawlPage``: discovered URL registry, unique per source. Metadata only: no page
  content is stored, and no knowledge document or version is created from a page.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.crawling import constants as c
from app.modules.crawling.constants import (
    CrawlEventType,
    CrawlJobStatus,
    DiscoveryMethod,
    PageStatus,
    RobotsPolicy,
)
from app.modules.knowledge.constants import sql_in

_ACTIVE = ", ".join(repr(str(s)) for s in sorted(c.ACTIVE_JOB_STATUSES))


def _jsonb() -> Mapped[dict[str, Any]]:
    return mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))


def _text_array() -> Mapped[list[str]]:
    return mapped_column(ARRAY(String(253)), default=list, server_default=text("'{}'::varchar[]"))


class WebsiteCrawlConfig(TimestampMixin, Base):
    __tablename__ = "website_crawl_configs"
    __table_args__ = (
        CheckConstraint(f"max_depth BETWEEN 0 AND {c.MAX_DEPTH}", name="max_depth_range"),
        CheckConstraint(f"max_pages BETWEEN 1 AND {c.MAX_PAGES}", name="max_pages_range"),
        CheckConstraint(
            f"requests_per_second BETWEEN {c.MIN_REQUESTS_PER_SECOND} AND {c.MAX_REQUESTS_PER_SECOND}",
            name="rate_range",
        ),
        CheckConstraint(f"concurrency BETWEEN 1 AND {c.MAX_CONCURRENCY}", name="concurrency_range"),
        CheckConstraint(
            f"connect_timeout_seconds BETWEEN {c.MIN_TIMEOUT_SECONDS} AND {c.MAX_CONNECT_TIMEOUT_SECONDS}",
            name="connect_timeout_range",
        ),
        CheckConstraint(
            f"read_timeout_seconds BETWEEN {c.MIN_TIMEOUT_SECONDS} AND {c.MAX_READ_TIMEOUT_SECONDS}",
            name="read_timeout_range",
        ),
        CheckConstraint(
            f"max_response_bytes BETWEEN {c.MIN_RESPONSE_BYTES} AND {c.MAX_RESPONSE_BYTES}",
            name="response_bytes_range",
        ),
        CheckConstraint(sql_in("robots_policy", RobotsPolicy), name="robots_policy_valid"),
        CheckConstraint(
            f"cardinality(allowed_domains) BETWEEN 1 AND {c.MAX_DOMAINS}", name="allowed_domains_count"
        ),
        CheckConstraint(f"cardinality(allowed_subdomains) <= {c.MAX_DOMAINS}", name="subdomains_count"),
        CheckConstraint(
            f"cardinality(include_patterns) <= {c.MAX_PATTERNS} "
            f"AND cardinality(exclude_patterns) <= {c.MAX_PATTERNS}",
            name="patterns_count",
        ),
        CheckConstraint("length(btrim(user_agent)) > 0", name="user_agent_not_empty"),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="RESTRICT"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    allowed_domains: Mapped[list[str]] = _text_array()
    allowed_subdomains: Mapped[list[str]] = _text_array()
    max_depth: Mapped[int] = mapped_column(SmallInteger)
    max_pages: Mapped[int] = mapped_column(Integer)
    requests_per_second: Mapped[float] = mapped_column(Float)
    concurrency: Mapped[int] = mapped_column(SmallInteger)
    connect_timeout_seconds: Mapped[float] = mapped_column(Float)
    read_timeout_seconds: Mapped[float] = mapped_column(Float)
    max_response_bytes: Mapped[int] = mapped_column(Integer)
    user_agent: Mapped[str] = mapped_column(String(c.MAX_USER_AGENT_LENGTH))
    sitemap_discovery: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    robots_policy: Mapped[str] = mapped_column(
        String(16), default=RobotsPolicy.RESPECT.value, server_default=RobotsPolicy.RESPECT.value
    )
    include_patterns: Mapped[list[str]] = _text_array()
    exclude_patterns: Mapped[list[str]] = _text_array()
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class WebsiteCrawlJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "website_crawl_jobs"
    __table_args__ = (
        CheckConstraint(sql_in("status", CrawlJobStatus), name="status_valid"),
        CheckConstraint("status <> 'running' OR started_at IS NOT NULL", name="running_started"),
        CheckConstraint(
            "status NOT IN ('completed', 'failed', 'cancelled') OR finished_at IS NOT NULL",
            name="terminal_finished",
        ),
        CheckConstraint("status <> 'failed' OR error_code IS NOT NULL", name="failure_has_code"),
        # A running job always has an owner and a lease; no other status may hold one.
        CheckConstraint(
            "(status = 'running') = (worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="lease_consistent",
        ),
        CheckConstraint(
            "pages_discovered >= 0 AND pages_fetched >= 0 AND pages_failed >= 0 AND urls_rejected >= 0 "
            "AND robots_blocked >= 0 AND bytes_downloaded >= 0",
            name="counters_non_negative",
        ),
        CheckConstraint(
            "finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at", name="time_order"
        ),
        # One active job per source: duplicates are rejected by the database, not only the API.
        Index(
            "uq_website_crawl_jobs_active_source",
            "source_id",
            unique=True,
            postgresql_where=text(f"status IN ({_ACTIVE})"),
        ),
        Index("ix_website_crawl_jobs_status_created_at", "status", "created_at"),
        Index("ix_website_crawl_jobs_source_id_created_at", "source_id", "created_at"),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(
        String(16), default=CrawlJobStatus.PENDING.value, server_default=CrawlJobStatus.PENDING.value
    )
    config_snapshot: Mapped[dict[str, Any]] = _jsonb()
    pages_discovered: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pages_fetched: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pages_failed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    urls_rejected: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    robots_blocked: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    bytes_downloaded: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    worker_id: Mapped[str | None] = mapped_column(String(100))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    requested_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class WebsiteCrawlJobEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only (UPDATE/DELETE rejected by trigger). Messages never hold page content or IPs."""

    __tablename__ = "website_crawl_job_events"
    __table_args__ = (
        CheckConstraint(sql_in("event_type", CrawlEventType), name="event_type_valid"),
        CheckConstraint(
            f"from_status IS NULL OR {sql_in('from_status', CrawlJobStatus)}", name="from_status_valid"
        ),
        CheckConstraint(
            f"to_status IS NULL OR {sql_in('to_status', CrawlJobStatus)}", name="to_status_valid"
        ),
        Index("ix_website_crawl_job_events_job_id_created_at", "job_id", "created_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("website_crawl_jobs.id", ondelete="RESTRICT"))
    event_type: Mapped[str] = mapped_column(String(32))
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str | None] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(Text, default="", server_default="")
    details: Mapped[dict[str, Any]] = _jsonb()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )


class WebsiteCrawlPage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "website_crawl_pages"
    __table_args__ = (
        CheckConstraint(sql_in("crawl_status", PageStatus), name="crawl_status_valid"),
        CheckConstraint(sql_in("discovery_method", DiscoveryMethod), name="discovery_method_valid"),
        CheckConstraint(f"depth BETWEEN 0 AND {c.MAX_DEPTH + 1}", name="depth_range"),
        CheckConstraint("url_hash ~ '^[0-9a-f]{64}$'", name="url_hash_format"),
        CheckConstraint("http_status IS NULL OR http_status BETWEEN 100 AND 599", name="http_status_range"),
        CheckConstraint("content_length IS NULL OR content_length >= 0", name="content_length_non_negative"),
        Index("uq_website_crawl_pages_source_url", "source_id", "url_hash", unique=True),
        # Frontier lookup: pending pages of one job, shallowest first.
        Index("ix_website_crawl_pages_frontier", "last_job_id", "crawl_status", "depth"),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="RESTRICT"))
    last_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("website_crawl_jobs.id", ondelete="SET NULL")
    )
    url: Mapped[str] = mapped_column(String(2048))  # normalised
    url_hash: Mapped[str] = mapped_column(String(64))  # sha256(url): fixed-size unique key
    original_url: Mapped[str] = mapped_column(String(2048))  # as found (validated, no secrets)
    parent_url: Mapped[str | None] = mapped_column(String(2048))
    discovery_method: Mapped[str] = mapped_column(String(16))
    depth: Mapped[int] = mapped_column(SmallInteger)
    crawl_status: Mapped[str] = mapped_column(
        String(16), default=PageStatus.PENDING.value, server_default=PageStatus.PENDING.value
    )
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    content_type: Mapped[str | None] = mapped_column(String(100))
    content_length: Mapped[int | None] = mapped_column(BigInteger)
    canonical_url: Mapped[str | None] = mapped_column(String(2048))  # validated, in scope only
    title: Mapped[str | None] = mapped_column(String(c.MAX_TITLE_LENGTH))
    error_code: Mapped[str | None] = mapped_column(String(64))
    first_discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    last_discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    last_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
