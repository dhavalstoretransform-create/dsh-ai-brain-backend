"""Controlled values for the knowledge management system (KMS).

Each StrEnum becomes a ``CHECK (column IN (...))`` constraint, the same pattern Stage 2 uses
for ``refresh_tokens.revoked_reason``. Migrations copy the values literally, so changing a
list here needs a new migration as well.
"""

from enum import StrEnum


def sql_in(column: str, values: type[StrEnum]) -> str:
    """``column IN ('a', 'b')`` for a CHECK constraint."""
    return f"{column} IN ({', '.join(repr(str(v)) for v in values)})"


class SensitivityLevel(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


SENSITIVITY_RANK: dict[str, int] = {level.value: rank for rank, level in enumerate(SensitivityLevel)}


class SourceType(StrEnum):
    WEBSITE = "website"
    DOCUMENT = "document"  # an owner-supplied file such as a PDF
    PODCAST_SHOW = "podcast_show"  # the canonical show
    PODCAST_PLATFORM = "podcast_platform"  # a distribution platform for the show
    VIDEO_PLATFORM = "video_platform"
    MANUAL_ENTRY = "manual_entry"


class SourceStatus(StrEnum):
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    ACTIVE = "active"
    PAUSED = "paused"
    ARCHIVED = "archived"


# Source lifecycle (Stage 3.2). Changing status needs ``knowledge.approve``; registration never
# approves or activates. Only an ``active`` source is ever retrievable by agents.
SOURCE_TRANSITIONS: dict[SourceStatus, frozenset[SourceStatus]] = {
    SourceStatus.PENDING_REVIEW: frozenset(
        {SourceStatus.APPROVED, SourceStatus.REJECTED, SourceStatus.ARCHIVED}
    ),
    SourceStatus.APPROVED: frozenset({SourceStatus.ACTIVE, SourceStatus.ARCHIVED}),
    SourceStatus.REJECTED: frozenset({SourceStatus.PENDING_REVIEW, SourceStatus.ARCHIVED}),
    SourceStatus.ACTIVE: frozenset({SourceStatus.PAUSED, SourceStatus.ARCHIVED}),
    SourceStatus.PAUSED: frozenset({SourceStatus.ACTIVE, SourceStatus.ARCHIVED}),
    SourceStatus.ARCHIVED: frozenset(),
}

# Statuses in which a change to a review-relevant field sends the source back to review.
REVIEWED_SOURCE_STATUSES = frozenset({SourceStatus.APPROVED, SourceStatus.ACTIVE, SourceStatus.PAUSED})


class TrustLevel(StrEnum):
    OFFICIAL = "official"  # owned and published by the business
    DISTRIBUTION = "distribution"  # the hosting/distribution provider used by the business
    THIRD_PARTY = "third_party"  # aggregator or directory not controlled by the business
    UNTRUSTED = "untrusted"


class IngestionMethod(StrEnum):
    MANUAL_UPLOAD = "manual_upload"
    WEB_CRAWL = "web_crawl"
    RSS_FEED = "rss_feed"
    PLATFORM_API = "platform_api"
    TRANSCRIPT_IMPORT = "transcript_import"
    REFERENCE_ONLY = "reference_only"  # links are recorded, content is never fetched


class DocumentType(StrEnum):
    WEBPAGE = "webpage"
    PDF = "pdf"
    PODCAST_EPISODE = "podcast_episode"
    VIDEO = "video"
    TRANSCRIPT = "transcript"
    GUIDE = "guide"
    FAQ = "faq"
    ARTICLE = "article"
    OTHER = "other"


class DocumentStatus(StrEnum):
    DISCOVERED = "discovered"  # known to exist, no content captured
    REGISTERED = "registered"  # at least one version recorded, none active
    ACTIVE = "active"  # has an active current version
    ARCHIVED = "archived"


class VersionStatus(StrEnum):
    REGISTERED = "registered"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    INGESTION_PENDING = "ingestion_pending"
    PROCESSING = "processing"
    INDEXED = "indexed"
    ACTIVE = "active"
    REJECTED = "rejected"
    FAILED = "failed"
    SUPERSEDED = "superseded"
    ARCHIVED = "archived"


# Statuses a version may only hold once it has been approved (also a DB CHECK).
APPROVED_ONLY_STATUSES = frozenset(
    {
        VersionStatus.APPROVED,
        VersionStatus.INGESTION_PENDING,
        VersionStatus.PROCESSING,
        VersionStatus.INDEXED,
        VersionStatus.ACTIVE,
        VersionStatus.SUPERSEDED,
    }
)

# Allowed version status changes. Anything else is refused by the service layer.
VERSION_TRANSITIONS: dict[VersionStatus, frozenset[VersionStatus]] = {
    VersionStatus.REGISTERED: frozenset({VersionStatus.PENDING_APPROVAL, VersionStatus.ARCHIVED}),
    VersionStatus.PENDING_APPROVAL: frozenset(
        {VersionStatus.APPROVED, VersionStatus.REJECTED, VersionStatus.REGISTERED}
    ),
    VersionStatus.APPROVED: frozenset({VersionStatus.INGESTION_PENDING, VersionStatus.ARCHIVED}),
    VersionStatus.INGESTION_PENDING: frozenset({VersionStatus.PROCESSING, VersionStatus.FAILED}),
    VersionStatus.PROCESSING: frozenset({VersionStatus.INDEXED, VersionStatus.FAILED}),
    VersionStatus.INDEXED: frozenset({VersionStatus.ACTIVE, VersionStatus.ARCHIVED}),
    VersionStatus.ACTIVE: frozenset({VersionStatus.SUPERSEDED, VersionStatus.ARCHIVED}),
    VersionStatus.FAILED: frozenset({VersionStatus.INGESTION_PENDING, VersionStatus.ARCHIVED}),
    VersionStatus.REJECTED: frozenset({VersionStatus.ARCHIVED}),
    VersionStatus.SUPERSEDED: frozenset({VersionStatus.ARCHIVED}),
    VersionStatus.ARCHIVED: frozenset(),
}


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CHANGES_REQUESTED = "changes_requested"


class ChunkIndexingStatus(StrEnum):
    PENDING = "pending"
    INDEXED = "indexed"
    FAILED = "failed"
    DELETED = "deleted"  # removed from Qdrant; row kept for history


class ChunkType(StrEnum):
    """Stage 3.6 chunk kinds. ``section`` chunks are parents (a whole section, context only):
    they are never embedded or indexed themselves."""

    TEXT = "text"
    LIST = "list"
    TABLE = "table"
    CODE = "code"
    SECTION = "section"


class AccessLevel(StrEnum):
    DENY = "deny"
    METADATA = "metadata"  # may know the document exists (title, URL, references); no content
    RETRIEVE = "retrieve"  # may retrieve chunks of the active version
    FULL = "full"  # retrieve + full text of the active version


ACCESS_RANK: dict[str, int] = {level.value: rank for rank, level in enumerate(AccessLevel)}


class ReferencePlatform(StrEnum):
    WEBSITE = "website"
    YOUTUBE = "youtube"
    PODBAY = "podbay"
    CASTBOX = "castbox"
    CAPTIVATE = "captivate"
    AUDIBLE = "audible"
    PODCAST_ADDICT = "podcast_addict"
    APPLE_PODCASTS = "apple_podcasts"
    SPOTIFY = "spotify"
    OTHER = "other"


class ReferenceType(StrEnum):
    CHANNEL = "channel"
    SHOW = "show"
    EPISODE = "episode"
    PAGE = "page"
    FILE = "file"


class ReferenceVerification(StrEnum):
    UNVERIFIED = "unverified"
    VERIFIED = "verified"
    BROKEN = "broken"


class TaxonomyType(StrEnum):
    TOPIC = "topic"
    CATEGORY = "category"
    AUDIENCE = "audience"
    CONTENT_FORMAT = "content_format"
    TAG = "tag"


class TaxonomyAssignment(StrEnum):
    MANUAL = "manual"
    AUTOMATIC = "automatic"


class AuditEntity(StrEnum):
    SOURCE = "source"
    DOCUMENT = "document"
    VERSION = "version"
    CHUNK = "chunk"
    APPROVAL = "approval"
    AGENT = "agent"
    AGENT_ACCESS = "agent_access"
    INGESTION_JOB = "ingestion_job"
    REFERENCE = "reference"
    TAXONOMY = "taxonomy"
