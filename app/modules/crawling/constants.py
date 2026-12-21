"""Crawl statuses, transitions and hard limits.

The limits below are the absolute bounds: request schemas, CHECK constraints and the worker all
enforce them, so no configuration can make a crawl unbounded.
"""

from enum import StrEnum


class CrawlJobStatus(StrEnum):
    PENDING = "pending"  # created, not started
    QUEUED = "queued"  # waiting for a worker
    RUNNING = "running"  # claimed by a worker (lease)
    PAUSED = "paused"  # stopped by an operator; frontier kept
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE_JOB_STATUSES = frozenset(
    {CrawlJobStatus.PENDING, CrawlJobStatus.QUEUED, CrawlJobStatus.RUNNING, CrawlJobStatus.PAUSED}
)
TERMINAL_JOB_STATUSES = frozenset({CrawlJobStatus.COMPLETED, CrawlJobStatus.FAILED, CrawlJobStatus.CANCELLED})

JOB_TRANSITIONS: dict[CrawlJobStatus, frozenset[CrawlJobStatus]] = {
    CrawlJobStatus.PENDING: frozenset({CrawlJobStatus.QUEUED, CrawlJobStatus.CANCELLED}),
    CrawlJobStatus.QUEUED: frozenset(
        {CrawlJobStatus.RUNNING, CrawlJobStatus.PAUSED, CrawlJobStatus.CANCELLED}
    ),
    CrawlJobStatus.RUNNING: frozenset(
        {
            CrawlJobStatus.PAUSED,
            CrawlJobStatus.COMPLETED,
            CrawlJobStatus.FAILED,
            CrawlJobStatus.CANCELLED,
        }
    ),
    CrawlJobStatus.PAUSED: frozenset({CrawlJobStatus.QUEUED, CrawlJobStatus.CANCELLED}),
    CrawlJobStatus.COMPLETED: frozenset(),
    CrawlJobStatus.FAILED: frozenset(),  # a new job is created instead of retrying a failed one
    CrawlJobStatus.CANCELLED: frozenset(),
}


class CrawlEventType(StrEnum):
    CREATED = "created"
    STATUS_CHANGED = "status_changed"
    LEASE_RECOVERED = "lease_recovered"
    PROGRESS = "progress"
    ROBOTS = "robots"
    SITEMAP = "sitemap"
    WARNING = "warning"
    ERROR = "error"


class PageStatus(StrEnum):
    PENDING = "pending"  # in the frontier of its last job
    FETCHED = "fetched"
    BLOCKED_ROBOTS = "blocked_robots"
    SKIPPED = "skipped"  # beyond depth, page limit or a non-HTML type that is not followed
    FAILED = "failed"


class DiscoveryMethod(StrEnum):
    SEED = "seed"
    SITEMAP = "sitemap"
    LINK = "link"
    REDIRECT = "redirect"


class RobotsPolicy(StrEnum):
    # RFC 9309 behaviour (with 401/403 treated as "disallow all", see robots.py).
    RESPECT = "respect"
    # Any robots.txt response other than a parsable 200 or a 404/410 disallows everything.
    STRICT = "strict"


# --- Hard limits (schemas, CHECK constraints and worker share these) ---------------------------
MAX_DEPTH = 10
MAX_PAGES = 10_000
MIN_REQUESTS_PER_SECOND = 0.05
MAX_REQUESTS_PER_SECOND = 5.0
MAX_CONCURRENCY = 4
MIN_TIMEOUT_SECONDS = 1.0
MAX_CONNECT_TIMEOUT_SECONDS = 30.0
MAX_READ_TIMEOUT_SECONDS = 60.0
MIN_RESPONSE_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_DOMAINS = 20
MAX_PATTERNS = 50
MAX_PATTERN_LENGTH = 200
MAX_USER_AGENT_LENGTH = 200

# Defaults for a new configuration: small, polite and bounded.
DEFAULT_MAX_DEPTH = 3
DEFAULT_MAX_PAGES = 500
DEFAULT_REQUESTS_PER_SECOND = 1.0
DEFAULT_CONCURRENCY = 1
DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 15.0
DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_USER_AGENT = "DSH-AI-Brain-Crawler/0.1"

# Worker-side bounds that are not configurable per source.
ROBOTS_MAX_BYTES = 500 * 1024  # RFC 9309: parse at least the first 500 KiB
ROBOTS_CACHE_SECONDS = 24 * 3600  # RFC 9309: should not cache for more than 24 hours
MAX_CRAWL_DELAY_SECONDS = 60.0  # a robots Crawl-delay above this is capped (and the delay logged)
SITEMAP_MAX_BYTES = 10 * 1024 * 1024
SITEMAP_MAX_ENTRIES = 50_000  # sitemaps.org protocol limit per file
SITEMAP_MAX_FILES = 50  # sitemap documents fetched per job (indexes included)
SITEMAP_MAX_NESTING = 2  # index -> sitemap -> (no further)
MAX_LINKS_PER_PAGE = 1_000
MAX_QUERY_VARIANTS_PER_PATH = 50  # pagination / calendar trap guard
MAX_PATH_SEGMENTS = 20
MAX_REPEATED_SEGMENT = 3
MAX_QUERY_PARAMS = 10
MAX_RETRY_AFTER_SECONDS = 300.0
MAX_TITLE_LENGTH = 300
