"""ORM model: the append-only history of content extractions (Stage 3.5).

One row per extraction attempt that reached the extractor (including failures), linked to its
job, source, and exactly one input: a document version or a discovered website page. Rows are
never updated or deleted (``kms_append_only`` trigger): reprocessing adds a row, so earlier
results stay available. The text itself is not in the database: raw text, normalised text and
the structured metadata document are private storage objects under generated keys, recorded
here with their SHA-256 and size so every read can be verified.

Provenance recorded per row: source / document / version / page, input checksum and size,
extractor name and version, engine (library and version), normaliser and quality-check
versions, timestamps, and for pages the fetched URL, HTTP status and content type.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, UUIDPrimaryKeyMixin
from app.modules.extraction.types import ExtractionStatus, InputFormat
from app.modules.knowledge.constants import sql_in


class InputKind(StrEnum):
    DOCUMENT_VERSION = "document_version"
    WEBSITE_PAGE = "website_page"


_SHA256 = "~ '^[0-9a-f]{64}$'"
_KEY_SAFE = (
    "{col} IS NULL OR ({col} !~ '^/' AND {col} !~ '(^|/)\\.\\.(/|$)' "
    "AND {col} !~ '^[a-zA-Z][a-zA-Z0-9+.-]*:' AND {col} !~ '[[:cntrl:]\\\\]')"
)
_OUTPUT_COLUMNS = (
    "raw_text_key",
    "raw_text_sha256",
    "raw_text_bytes",
    "normalized_text_key",
    "normalized_text_sha256",
    "normalized_text_bytes",
    "metadata_key",
    "metadata_sha256",
    "metadata_bytes",
    "storage_provider",
)
# Stored outputs exist exactly when the extraction produced a result (any status but failed).
_OUTPUTS_PRESENT = " AND ".join(f"{col} IS NOT NULL" for col in _OUTPUT_COLUMNS)
_OUTPUTS_ABSENT = " AND ".join(f"{col} IS NULL" for col in _OUTPUT_COLUMNS)
_REUSABLE = "status <> 'failed'"


class KnowledgeExtraction(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "knowledge_extractions"
    __table_args__ = (
        CheckConstraint(sql_in("input_kind", InputKind), name="input_kind_valid"),
        CheckConstraint(sql_in("input_format", InputFormat), name="input_format_valid"),
        CheckConstraint(sql_in("status", ExtractionStatus), name="status_valid"),
        CheckConstraint("num_nonnulls(version_id, page_id) = 1", name="one_input"),
        CheckConstraint("version_id IS NULL OR document_id IS NOT NULL", name="version_needs_document"),
        CheckConstraint(
            "(input_kind = 'document_version') = (version_id IS NOT NULL)", name="input_kind_consistent"
        ),
        CheckConstraint(f"input_sha256 {_SHA256}", name="input_sha256_format"),
        CheckConstraint("input_size >= 0", name="input_size_non_negative"),
        CheckConstraint(
            f"(status = 'failed' AND {_OUTPUTS_ABSENT}) OR (status <> 'failed' AND {_OUTPUTS_PRESENT})",
            name="outputs_match_status",
        ),
        CheckConstraint("status <> 'failed' OR error_code IS NOT NULL", name="failure_has_code"),
        CheckConstraint(
            f"raw_text_sha256 IS NULL OR (raw_text_sha256 {_SHA256} AND normalized_text_sha256 {_SHA256} "
            f"AND metadata_sha256 {_SHA256})",
            name="output_sha256_format",
        ),
        CheckConstraint(
            "raw_text_bytes IS NULL OR (raw_text_bytes >= 0 AND normalized_text_bytes >= 0 "
            "AND metadata_bytes >= 0)",
            name="output_bytes_non_negative",
        ),
        CheckConstraint(_KEY_SAFE.format(col="raw_text_key"), name="raw_text_key_safe"),
        CheckConstraint(_KEY_SAFE.format(col="normalized_text_key"), name="normalized_text_key_safe"),
        CheckConstraint(_KEY_SAFE.format(col="metadata_key"), name="metadata_key_safe"),
        CheckConstraint(
            "storage_provider IS NULL OR storage_provider ~ '^[a-z][a-z0-9_]{1,31}$'",
            name="storage_provider_format",
        ),
        CheckConstraint("char_count >= 0 AND word_count >= 0", name="counts_non_negative"),
        CheckConstraint("page_count IS NULL OR page_count >= 0", name="page_count_non_negative"),
        CheckConstraint("http_status IS NULL OR http_status BETWEEN 100 AND 599", name="http_status_range"),
        CheckConstraint(
            "source_url IS NULL OR source_url ~ '^https?://[^[:space:]]+$'", name="source_url_format"
        ),
        ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["knowledge_document_versions.id", "knowledge_document_versions.document_id"],
            ondelete="RESTRICT",
        ),
        # Stage 3.6: target of the chunking-run FK that keeps a run on its own version's extraction.
        UniqueConstraint("id", "version_id", name="uq_knowledge_extractions_id_version_id"),
        # Idempotent reuse: the same input processed by the same extractor and normaliser
        # versions has one usable result per version / page.
        Index(
            "uq_knowledge_extractions_version_result",
            "version_id",
            "input_sha256",
            "extractor",
            "extractor_version",
            "normalizer_version",
            unique=True,
            postgresql_where=text(f"{_REUSABLE} AND version_id IS NOT NULL"),
        ),
        Index(
            "uq_knowledge_extractions_page_result",
            "page_id",
            "input_sha256",
            "extractor",
            "extractor_version",
            "normalizer_version",
            unique=True,
            postgresql_where=text(f"{_REUSABLE} AND page_id IS NOT NULL"),
        ),
        Index("ix_knowledge_extractions_version_created", "version_id", "created_at"),
        Index("ix_knowledge_extractions_page_created", "page_id", "created_at"),
        Index("ix_knowledge_extractions_source_created", "source_id", "created_at"),
        Index("ix_knowledge_extractions_job_id", "job_id"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ingestion_jobs.id", ondelete="RESTRICT"))
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="RESTRICT"))
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="RESTRICT")
    )
    version_id: Mapped[uuid.UUID | None] = mapped_column()
    page_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("website_crawl_pages.id", ondelete="RESTRICT")
    )
    input_kind: Mapped[str] = mapped_column(String(32))
    input_format: Mapped[str] = mapped_column(String(16))
    input_sha256: Mapped[str] = mapped_column(String(64))
    input_size: Mapped[int] = mapped_column(BigInteger)
    content_type: Mapped[str | None] = mapped_column(String(127))
    source_url: Mapped[str | None] = mapped_column(String(2048))
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    extractor: Mapped[str] = mapped_column(String(32))
    extractor_version: Mapped[str] = mapped_column(String(16))
    engine: Mapped[str] = mapped_column(String(64))
    normalizer_version: Mapped[str] = mapped_column(String(16))
    quality_version: Mapped[str] = mapped_column(String(16))

    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)

    storage_provider: Mapped[str | None] = mapped_column(String(32))
    raw_text_key: Mapped[str | None] = mapped_column(String(1024))
    raw_text_sha256: Mapped[str | None] = mapped_column(String(64))
    raw_text_bytes: Mapped[int | None] = mapped_column(BigInteger)
    normalized_text_key: Mapped[str | None] = mapped_column(String(1024))
    normalized_text_sha256: Mapped[str | None] = mapped_column(String(64))
    normalized_text_bytes: Mapped[int | None] = mapped_column(BigInteger)
    metadata_key: Mapped[str | None] = mapped_column(String(1024))
    metadata_sha256: Mapped[str | None] = mapped_column(String(64))
    metadata_bytes: Mapped[int | None] = mapped_column(BigInteger)

    char_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    word_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    page_count: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str | None] = mapped_column(String(500))
    language: Mapped[str | None] = mapped_column(String(35))
    # Small, text-free summaries: document metadata (title, author, dates, canonical URL …)
    # and the structured quality warnings. Never the extracted text.
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    quality: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    extracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
