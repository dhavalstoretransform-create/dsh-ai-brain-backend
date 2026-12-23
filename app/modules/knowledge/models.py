"""ORM models of the knowledge management system (KMS).

Design: docs/stage-3/KMS_DATABASE_DESIGN.md. Summary:

* A *source* is where knowledge comes from (website, PDF, podcast show, platform).
* A *document* is one logical item (a page, a PDF, an episode). Each episode exists once,
  however many platforms carry it; platform URLs are *source references*.
* A *version* is an immutable capture of a document's content. Only an approved version can
  move into ingestion and become active; at most one version per document is active.
* *Chunks* are the retrievable pieces of a version. Vectors live in Qdrant (``qdrant_point_id``),
  never here.
* *Agents* (OWNER, LEARNING, ...) see knowledge only through explicit *agent access* rules.

Database-enforced invariants (constraints here, triggers in the migration) are listed in the
design document; the service layer adds permission checks and status-transition rules.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.knowledge.constants import (
    AccessLevel,
    ApprovalStatus,
    AuditEntity,
    ChunkIndexingStatus,
    ChunkType,
    DocumentStatus,
    DocumentType,
    IngestionMethod,
    ReferencePlatform,
    ReferenceType,
    ReferenceVerification,
    SensitivityLevel,
    SourceStatus,
    SourceType,
    TaxonomyAssignment,
    TaxonomyType,
    TrustLevel,
    VersionStatus,
    sql_in,
)

_USERS_FK = "users.id"
_EMPTY_JSON = text("'{}'::jsonb")
_URL_CHECK = "~ '^https?://[^[:space:]]+$'"
_SLUG_CHECK = "~ '^[a-z0-9]+(-[a-z0-9]+)*$'"
_SHA256_CHECK = "~ '^[0-9a-f]{64}$'"


def _actor(*, index: bool = False) -> Mapped[uuid.UUID | None]:
    """A user reference kept for history: survives the user being removed (SET NULL)."""
    return mapped_column(ForeignKey(_USERS_FK, ondelete="SET NULL"), index=index)


def _metadata() -> Mapped[dict[str, Any]]:
    return mapped_column("metadata", JSONB, default=dict, server_default=_EMPTY_JSON)


def _sensitivity(default: SensitivityLevel) -> Mapped[str]:
    return mapped_column(String(20), default=default.value, server_default=default.value)


# --- Sources ------------------------------------------------------------------------------------


class KnowledgeSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_sources"
    __table_args__ = (
        CheckConstraint(sql_in("source_type", SourceType), name="source_type_valid"),
        CheckConstraint(sql_in("status", SourceStatus), name="status_valid"),
        CheckConstraint(sql_in("trust_level", TrustLevel), name="trust_level_valid"),
        CheckConstraint(sql_in("ingestion_method", IngestionMethod), name="ingestion_method_valid"),
        CheckConstraint(sql_in("sensitivity_level", SensitivityLevel), name="sensitivity_valid"),
        CheckConstraint(f"slug {_SLUG_CHECK}", name="slug_format"),
        CheckConstraint("length(btrim(name)) > 0", name="name_not_empty"),
        CheckConstraint(f"base_url IS NULL OR base_url {_URL_CHECK}", name="base_url_format"),
        CheckConstraint("canonical_source_id IS NULL OR canonical_source_id <> id", name="not_own_canonical"),
        Index(
            "uq_knowledge_sources_base_url",
            "base_url",
            unique=True,
            postgresql_where=text("base_url IS NOT NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    source_type: Mapped[str] = mapped_column(String(32))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    base_url: Mapped[str | None] = mapped_column(String(2048))
    trust_level: Mapped[str] = mapped_column(String(32))
    ingestion_method: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(
        String(32),
        default=SourceStatus.PENDING_REVIEW.value,
        server_default=SourceStatus.PENDING_REVIEW.value,
    )
    sensitivity_level: Mapped[str] = _sensitivity(SensitivityLevel.INTERNAL)
    # Distribution platforms point at the canonical source they carry (e.g. Podbay -> the show).
    canonical_source_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="RESTRICT"), index=True
    )
    owner_user_id: Mapped[uuid.UUID | None] = _actor()
    created_by_id: Mapped[uuid.UUID | None] = _actor()
    updated_by_id: Mapped[uuid.UUID | None] = _actor()
    metadata_: Mapped[dict[str, Any]] = _metadata()


# --- Documents and versions ---------------------------------------------------------------------


class KnowledgeDocument(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        CheckConstraint(sql_in("document_type", DocumentType), name="document_type_valid"),
        CheckConstraint(sql_in("status", DocumentStatus), name="status_valid"),
        CheckConstraint(sql_in("sensitivity_level", SensitivityLevel), name="sensitivity_valid"),
        CheckConstraint("length(btrim(title)) > 0", name="title_not_empty"),
        CheckConstraint(f"canonical_url IS NULL OR canonical_url {_URL_CHECK}", name="canonical_url_format"),
        CheckConstraint("parent_document_id IS NULL OR parent_document_id <> id", name="not_own_parent"),
        # An active document always points at a version (which the FK keeps inside this document).
        CheckConstraint("status <> 'active' OR current_version_id IS NOT NULL", name="active_has_version"),
        CheckConstraint("status <> 'archived' OR archived_at IS NOT NULL", name="archived_has_timestamp"),
        # The current version must belong to this document: composite FK onto (id, document_id).
        ForeignKeyConstraint(
            ["current_version_id", "id"],
            ["knowledge_document_versions.id", "knowledge_document_versions.document_id"],
            name="fk_knowledge_documents_current_version",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        Index(
            "uq_knowledge_documents_source_id_external_id",
            "source_id",
            "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL"),
        ),
        Index(
            "uq_knowledge_documents_canonical_url",
            "canonical_url",
            unique=True,
            postgresql_where=text("canonical_url IS NOT NULL"),
        ),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="RESTRICT"), index=True
    )
    parent_document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="RESTRICT"), index=True
    )
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    title: Mapped[str] = mapped_column(String(500))
    document_type: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str | None] = mapped_column(String(255))
    canonical_url: Mapped[str | None] = mapped_column(String(2048))
    language: Mapped[str] = mapped_column(String(16), default="en", server_default="en")
    status: Mapped[str] = mapped_column(
        String(32), default=DocumentStatus.DISCOVERED.value, server_default=DocumentStatus.DISCOVERED.value
    )
    sensitivity_level: Mapped[str] = _sensitivity(SensitivityLevel.INTERNAL)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_user_id: Mapped[uuid.UUID | None] = _actor()
    created_by_id: Mapped[uuid.UUID | None] = _actor()
    updated_by_id: Mapped[uuid.UUID | None] = _actor()
    metadata_: Mapped[dict[str, Any]] = _metadata()


_APPROVED_ONLY = "'approved', 'ingestion_pending', 'processing', 'indexed', 'active', 'superseded'"


class KnowledgeDocumentVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An immutable capture of a document's content.

    Content-defining columns cannot be updated and rows cannot be deleted (migration triggers).
    Only workflow columns (status, approval, timestamps, failure reason) change over time.
    """

    __tablename__ = "knowledge_document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version_number", name="uq_knowledge_document_versions_number"),
        UniqueConstraint("document_id", "content_hash", name="uq_knowledge_document_versions_hash"),
        # Target of the composite FKs that keep chunks/approvals/current_version in one document.
        UniqueConstraint("id", "document_id", name="uq_knowledge_document_versions_id_document_id"),
        CheckConstraint(sql_in("status", VersionStatus), name="status_valid"),
        CheckConstraint(sql_in("approval_status", ApprovalStatus), name="approval_status_valid"),
        CheckConstraint("version_number > 0", name="version_number_positive"),
        CheckConstraint(f"content_hash {_SHA256_CHECK}", name="content_hash_sha256"),
        CheckConstraint(
            f"status NOT IN ({_APPROVED_ONLY}) OR approval_status = 'approved'", name="approved_before_ingest"
        ),
        CheckConstraint("status <> 'rejected' OR approval_status = 'rejected'", name="rejected_consistent"),
        # approved_by_id may later be NULL (user removed, FK SET NULL); knowledge_approvals keeps the history.
        CheckConstraint(
            "approval_status <> 'approved' OR approved_at IS NOT NULL",
            name="approval_recorded",
        ),
        CheckConstraint("status <> 'active' OR activated_at IS NOT NULL", name="activation_recorded"),
        CheckConstraint("status <> 'failed' OR failure_reason IS NOT NULL", name="failure_recorded"),
        # Storage reference: both or neither; a relative key without traversal or scheme.
        CheckConstraint("(storage_provider IS NULL) = (storage_key IS NULL)", name="storage_ref_complete"),
        CheckConstraint(
            "storage_key IS NULL OR (storage_key !~ '^/' AND storage_key !~ '(^|/)\\.\\.(/|$)' "
            "AND storage_key !~ '^[a-zA-Z][a-zA-Z0-9+.-]*:' AND storage_key !~ '[[:cntrl:]\\\\]')",
            name="storage_key_safe",
        ),
        CheckConstraint(
            "storage_provider IS NULL OR storage_provider ~ '^[a-z][a-z0-9_]{1,31}$'",
            name="storage_provider_format",
        ),
        CheckConstraint(
            "mime_type IS NULL OR mime_type ~ '^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$'",
            name="mime_type_format",
        ),
        CheckConstraint("file_size_bytes IS NULL OR file_size_bytes >= 0", name="file_size_non_negative"),
        CheckConstraint(f"source_url IS NULL OR source_url {_URL_CHECK}", name="source_url_format"),
        # At most one active version per document.
        Index(
            "uq_knowledge_document_versions_one_active",
            "document_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_knowledge_document_versions_status", "status"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_documents.id", ondelete="RESTRICT"))
    version_number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        String(32), default=VersionStatus.REGISTERED.value, server_default=VersionStatus.REGISTERED.value
    )
    approval_status: Mapped[str] = mapped_column(
        String(32), default=ApprovalStatus.PENDING.value, server_default=ApprovalStatus.PENDING.value
    )
    # --- immutable content definition ---
    content_hash: Mapped[str] = mapped_column(String(64))  # SHA-256 hex of the captured content
    storage_provider: Mapped[str | None] = mapped_column(String(32))
    storage_key: Mapped[str | None] = mapped_column(String(1024))
    mime_type: Mapped[str | None] = mapped_column(String(127))
    file_size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    original_filename: Mapped[str | None] = mapped_column(String(255))
    source_url: Mapped[str | None] = mapped_column(String(2048))
    change_summary: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_by_id: Mapped[uuid.UUID | None] = _actor()
    # --- workflow state ---
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by_id: Mapped[uuid.UUID | None] = _actor()
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_reason: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict[str, Any]] = _metadata()


class KnowledgeChunk(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A retrievable piece of one version. Text lives here; the vector lives in Qdrant.

    Stage 3.6: every chunk belongs to a chunking run (``knowledge_chunking_runs``), which holds
    the provenance shared by its chunks (source, extraction, strategy, tokenizer, configuration).
    A version can have several runs (history); ``chunk_index`` is unique within a run. Section
    details live in ``metadata``: ``heading_path``, ``section_index``, ``part``/``parts``,
    ``overlap_tokens`` and, when present, ``table_header_repeated`` and ``merged_sections``.
    """

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("chunking_run_id", "chunk_index", name="uq_knowledge_chunks_run_chunk_index"),
        # Target of the parent and embedding FKs that keep references inside one run.
        UniqueConstraint("id", "chunking_run_id", name="uq_knowledge_chunks_id_run_id"),
        ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["knowledge_document_versions.id", "knowledge_document_versions.document_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["chunking_run_id", "version_id"],
            ["knowledge_chunking_runs.id", "knowledge_chunking_runs.version_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["parent_chunk_id", "chunking_run_id"],
            ["knowledge_chunks.id", "knowledge_chunks.chunking_run_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(sql_in("chunk_type", ChunkType), name="chunk_type_valid"),
        CheckConstraint("parent_chunk_id IS NULL OR parent_chunk_id <> id", name="parent_not_self"),
        CheckConstraint("chunk_type <> 'section' OR parent_chunk_id IS NULL", name="section_has_no_parent"),
        CheckConstraint(
            "(page_start IS NULL AND page_end IS NULL) OR (page_start >= 1 AND page_end >= page_start)",
            name="page_range_valid",
        ),
        CheckConstraint(sql_in("indexing_status", ChunkIndexingStatus), name="indexing_status_valid"),
        CheckConstraint("chunk_index >= 0", name="chunk_index_non_negative"),
        CheckConstraint("token_count >= 0", name="token_count_non_negative"),
        CheckConstraint("length(content) > 0", name="content_not_empty"),
        CheckConstraint(f"content_hash {_SHA256_CHECK}", name="content_hash_sha256"),
        CheckConstraint(
            "(char_start IS NULL AND char_end IS NULL) OR (char_start >= 0 AND char_end >= char_start)",
            name="char_range_valid",
        ),
        CheckConstraint(
            "indexing_status <> 'indexed' OR (qdrant_point_id IS NOT NULL AND qdrant_collection IS NOT NULL)",
            name="indexed_has_point",
        ),
        Index("ix_knowledge_chunks_document_id", "document_id"),
        Index("ix_knowledge_chunks_version_id", "version_id"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column()
    version_id: Mapped[uuid.UUID] = mapped_column()
    chunking_run_id: Mapped[uuid.UUID] = mapped_column()
    chunk_index: Mapped[int] = mapped_column(Integer)
    chunk_type: Mapped[str] = mapped_column(String(16))
    parent_chunk_id: Mapped[uuid.UUID | None] = mapped_column()
    page_start: Mapped[int | None] = mapped_column(Integer)
    page_end: Mapped[int | None] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    token_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    char_start: Mapped[int | None] = mapped_column(Integer)
    char_end: Mapped[int | None] = mapped_column(Integer)
    indexing_status: Mapped[str] = mapped_column(
        String(16),
        default=ChunkIndexingStatus.PENDING.value,
        server_default=ChunkIndexingStatus.PENDING.value,
    )
    qdrant_collection: Mapped[str | None] = mapped_column(String(100))
    qdrant_point_id: Mapped[uuid.UUID | None] = mapped_column(unique=True)
    embedding_model: Mapped[str | None] = mapped_column(String(100))
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_: Mapped[dict[str, Any]] = _metadata()


class KnowledgeApproval(UUIDPrimaryKeyMixin, Base):
    """Append-only approval history of a version (UPDATE/DELETE rejected by trigger).

    ``knowledge_document_versions.approval_status`` mirrors the latest row.
    """

    __tablename__ = "knowledge_approvals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["knowledge_document_versions.id", "knowledge_document_versions.document_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(sql_in("status", ApprovalStatus), name="status_valid"),
        Index("ix_knowledge_approvals_version_id_created_at", "version_id", "created_at"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(index=True)
    version_id: Mapped[uuid.UUID] = mapped_column()
    status: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[uuid.UUID | None] = _actor(index=True)
    comment: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )


# --- Agents and access --------------------------------------------------------------------------


class KnowledgeAgent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Knowledge-access identity of an AI agent.

    Behaviour (instructions, tools) stays in ``app.modules.agents.registry``; ``registry_key``
    links the two. Agents start inactive with a ``public`` sensitivity ceiling.
    """

    __tablename__ = "knowledge_agents"
    __table_args__ = (
        CheckConstraint("agent_code ~ '^[A-Z][A-Z0-9_]{1,31}$'", name="agent_code_format"),
        CheckConstraint(
            "registry_key IS NULL OR registry_key ~ '^[a-z][a-z0-9_]{1,48}$'", name="registry_key_format"
        ),
        CheckConstraint(sql_in("max_sensitivity_level", SensitivityLevel), name="max_sensitivity_valid"),
        CheckConstraint("length(btrim(name)) > 0", name="name_not_empty"),
    )

    agent_code: Mapped[str] = mapped_column(String(32), unique=True)
    registry_key: Mapped[str | None] = mapped_column(String(50), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    max_sensitivity_level: Mapped[str] = _sensitivity(SensitivityLevel.PUBLIC)
    created_by_id: Mapped[uuid.UUID | None] = _actor()
    updated_by_id: Mapped[uuid.UUID | None] = _actor()
    metadata_: Mapped[dict[str, Any]] = _metadata()


class KnowledgeAgentAccess(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One access rule: an agent's level for a whole source or for one document.

    Precedence (app.modules.knowledge.access): document rule > source rule > default deny.
    ``is_allowed`` is generated from ``access_level`` so the two can never disagree.
    """

    __tablename__ = "knowledge_agent_access"
    __table_args__ = (
        CheckConstraint("num_nonnulls(source_id, document_id) = 1", name="one_target"),
        CheckConstraint(sql_in("access_level", AccessLevel), name="access_level_valid"),
        Index(
            "uq_knowledge_agent_access_agent_source",
            "agent_id",
            "source_id",
            unique=True,
            postgresql_where=text("source_id IS NOT NULL"),
        ),
        Index(
            "uq_knowledge_agent_access_agent_document",
            "agent_id",
            "document_id",
            unique=True,
            postgresql_where=text("document_id IS NOT NULL"),
        ),
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_agents.id", ondelete="CASCADE"))
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="CASCADE"), index=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True
    )
    access_level: Mapped[str] = mapped_column(String(16))
    is_allowed: Mapped[bool] = mapped_column(Boolean, Computed("access_level <> 'deny'", persisted=True))
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    granted_by_id: Mapped[uuid.UUID | None] = _actor()


class KnowledgeAgentRole(UUIDPrimaryKeyMixin, Base):
    """A user role allowed to use an agent (Stage 3.8.2, D1). Default deny: a user may use an
    agent only through an explicit mapping of one of their roles; ``super_admin`` included (D7).
    Mappings are created only through the agent administration API, never seeded."""

    __tablename__ = "knowledge_agent_roles"
    __table_args__ = (UniqueConstraint("agent_id", "role_id", name="uq_knowledge_agent_roles_agent_role"),)

    agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("knowledge_agents.id", ondelete="CASCADE"))
    role_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roles.id", ondelete="RESTRICT"), index=True)
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    granted_by_id: Mapped[uuid.UUID | None] = _actor()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --- References, taxonomy, audit ----------------------------------------------------------------


class KnowledgeSourceReference(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A URL where a source or document is published (one episode -> many platform URLs)."""

    __tablename__ = "knowledge_source_references"
    __table_args__ = (
        CheckConstraint(sql_in("platform", ReferencePlatform), name="platform_valid"),
        CheckConstraint(sql_in("reference_type", ReferenceType), name="reference_type_valid"),
        CheckConstraint(sql_in("verification_status", ReferenceVerification), name="verification_valid"),
        CheckConstraint(f"reference_url {_URL_CHECK}", name="reference_url_format"),
        CheckConstraint("NOT is_canonical OR document_id IS NOT NULL", name="canonical_needs_document"),
        Index(
            "uq_knowledge_source_references_source_external",
            "source_id",
            "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL"),
        ),
        Index(
            "uq_knowledge_source_references_one_canonical",
            "document_id",
            unique=True,
            postgresql_where=text("is_canonical"),
        ),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="RESTRICT"), index=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="RESTRICT"), index=True
    )
    # Exact-match unique: callers normalise URLs (tracking parameters, fragments) before insert.
    reference_url: Mapped[str] = mapped_column(String(2048), unique=True)
    platform: Mapped[str] = mapped_column(String(32))
    reference_type: Mapped[str] = mapped_column(String(16))
    external_id: Mapped[str | None] = mapped_column(String(255))
    is_canonical: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    verification_status: Mapped[str] = mapped_column(
        String(16),
        default=ReferenceVerification.UNVERIFIED.value,
        server_default=ReferenceVerification.UNVERIFIED.value,
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_id: Mapped[uuid.UUID | None] = _actor()
    metadata_: Mapped[dict[str, Any]] = _metadata()


class KnowledgeTaxonomy(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_taxonomies"
    __table_args__ = (
        UniqueConstraint("taxonomy_type", "slug", name="uq_knowledge_taxonomies_type_slug"),
        UniqueConstraint("id", "taxonomy_type", name="uq_knowledge_taxonomies_id_type"),
        # A parent must have the same taxonomy type.
        ForeignKeyConstraint(
            ["parent_id", "taxonomy_type"],
            ["knowledge_taxonomies.id", "knowledge_taxonomies.taxonomy_type"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(sql_in("taxonomy_type", TaxonomyType), name="taxonomy_type_valid"),
        CheckConstraint(f"slug {_SLUG_CHECK}", name="slug_format"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="not_own_parent"),
        CheckConstraint("length(btrim(name)) > 0", name="name_not_empty"),
        Index("ix_knowledge_taxonomies_parent_id", "parent_id"),
    )

    taxonomy_type: Mapped[str] = mapped_column(String(32))
    slug: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(150))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    parent_id: Mapped[uuid.UUID | None] = mapped_column()
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    sort_order: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")


class KnowledgeDocumentTaxonomy(Base):
    __tablename__ = "knowledge_document_taxonomies"
    __table_args__ = (
        CheckConstraint(sql_in("assignment_method", TaxonomyAssignment), name="assignment_valid"),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)", name="confidence_range"
        ),
        Index("ix_knowledge_document_taxonomies_taxonomy_id", "taxonomy_id"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "knowledge_documents.id", ondelete="CASCADE", name="fk_knowledge_document_taxonomies_document"
        ),
        primary_key=True,
    )
    taxonomy_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(
            "knowledge_taxonomies.id", ondelete="CASCADE", name="fk_knowledge_document_taxonomies_taxonomy"
        ),
        primary_key=True,
    )
    assignment_method: Mapped[str] = mapped_column(
        String(16), default=TaxonomyAssignment.MANUAL.value, server_default=TaxonomyAssignment.MANUAL.value
    )
    confidence: Mapped[float | None] = mapped_column(Numeric(4, 3))
    assigned_by_id: Mapped[uuid.UUID | None] = _actor()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KnowledgeAuditLog(UUIDPrimaryKeyMixin, Base):
    """Append-only KMS audit trail (UPDATE/DELETE rejected by trigger).

    Values are redacted by ``app.modules.knowledge.audit``: never passwords/tokens, never
    document or chunk text.
    """

    __tablename__ = "knowledge_audit_logs"
    __table_args__ = (
        CheckConstraint(sql_in("entity_type", AuditEntity), name="entity_type_valid"),
        CheckConstraint("action ~ '^[a-z][a-z_]*(\\.[a-z][a-z_]*)+$'", name="action_format"),
        Index("ix_knowledge_audit_logs_entity", "entity_type", "entity_id", "created_at"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()"), index=True
    )
    actor_id: Mapped[uuid.UUID | None] = _actor(index=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    entity_type: Mapped[str] = mapped_column(String(32))
    entity_id: Mapped[uuid.UUID] = mapped_column()
    old_values: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    new_values: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ip_address: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(255))
    request_id: Mapped[str | None] = mapped_column(String(64))
