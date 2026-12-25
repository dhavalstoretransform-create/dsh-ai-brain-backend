"""Application settings.

All configuration comes from environment variables (optionally loaded from a
local ``.env`` file). Settings are validated once at startup so the process
fails fast on missing or unsafe configuration instead of failing at runtime.
"""

from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Literal, Self
from urllib.parse import unquote, urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_PLACEHOLDER_SECRETS = {"change-me", "changeme", "secret", "replace-me"}
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


# A Hugging Face repository / revision name segment: starts with a letter or digit, no "..", no
# path separators (repository ids are "owner/name").
HF_SEGMENT = r"[A-Za-z0-9][\w-]*(?:\.[\w-]+)*"
# Chunk tokenizer names (see ``app.modules.chunking.tokenizer``).
TOKENIZER_NAME_PATTERN = rf"tiktoken/cl100k_base|huggingface/{HF_SEGMENT}/{HF_SEGMENT}(@{HF_SEGMENT})?"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
        # A rejected value is never echoed in the error (it may be a secret or a URL with a password).
        hide_input_in_errors=True,
    )

    # --- Application ---------------------------------------------------------
    APP_NAME: str = "DSH AI Brain"
    APP_VERSION: str = "1.0.0"
    # Required, no default: a deployment that forgets it must not silently run with development
    # relaxations (served /docs, wildcard CORS, fake embedder). Startup fails instead.
    APP_ENV: Environment
    APP_DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"
    LOG_LEVEL: str = "INFO"

    # Comma-separated list of browser origins allowed to call the API.
    CORS_ORIGINS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )

    # --- Database ------------------------------------------------------------
    DATABASE_URL: SecretStr
    DATABASE_POOL_SIZE: int = Field(default=5, ge=1, le=50)
    DATABASE_MAX_OVERFLOW: int = Field(default=10, ge=0, le=100)
    DATABASE_POOL_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=60)
    DATABASE_POOL_RECYCLE_SECONDS: int = Field(default=1800, ge=60)
    DATABASE_CONNECT_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0, le=60)
    DATABASE_STATEMENT_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0, le=600)

    # --- Vector store --------------------------------------------------------
    QDRANT_URL: str
    QDRANT_API_KEY: SecretStr | None = None
    QDRANT_TIMEOUT_SECONDS: int = Field(default=5, ge=1, le=60)
    # Stage 3.7: every collection name starts with this prefix (one per environment sharing a
    # Qdrant server, e.g. dsh_dev / dsh_prod). Tests use their own test_ prefix.
    QDRANT_COLLECTION_PREFIX: str = Field(
        default="dsh_kms", pattern=r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$", max_length=30
    )

    # --- Health checks -------------------------------------------------------
    READINESS_CHECK_TIMEOUT_SECONDS: float = Field(default=3.0, gt=0, le=30)

    # --- LLM / embeddings ----------------------------------------------------
    LLM_PROVIDER: str | None = None
    LLM_API_KEY: SecretStr | None = None
    LLM_MODEL: str | None = None
    # Embeddings (Stage 3.6). Provider adapters live in ``app/integrations/llm``:
    # "huggingface_local" (a sentence-transformers model run on this machine's CPU/GPU, e.g.
    # BAAI/bge-m3) and "fake" (deterministic vectors, development and tests only). Empty = not
    # configured: embedding jobs then fail with ``embedding_not_configured``.
    EMBEDDING_PROVIDER: Literal["huggingface_local", "fake"] | None = None
    EMBEDDING_MODEL: str | None = Field(
        default=None,
        pattern=rf"^{HF_SEGMENT}(/{HF_SEGMENT})?$",
        max_length=200,
    )
    # Remote providers only (none yet); a local model needs no key.
    EMBEDDING_API_KEY: SecretStr | None = None
    EMBEDDING_DIMENSIONS: int | None = Field(default=None, ge=8, le=8192)
    # huggingface_local: model revision (a commit hash pins the exact weights; required in
    # production), device, precision, where weights are cached and whether they may be fetched.
    EMBEDDING_MODEL_REVISION: str | None = Field(default=None, pattern=rf"^{HF_SEGMENT}$", max_length=100)
    EMBEDDING_DEVICE: str = Field(default="auto", pattern=r"^(auto|cpu|mps|cuda(:\d{1,2})?)$")
    EMBEDDING_DTYPE: Literal["float32", "float16", "bfloat16"] = "float32"
    EMBEDDING_CACHE_DIR: str | None = None  # default: the Hugging Face cache (~/.cache/huggingface)
    EMBEDDING_ALLOW_DOWNLOAD: bool = True  # false = offline: weights must already be cached
    # Memory: texts per forward pass, padded tokens per forward pass (batch x longest text),
    # and the longest accepted input (longer inputs fail; they are never silently truncated).
    EMBEDDING_LOCAL_BATCH_SIZE: int = Field(default=8, ge=1, le=512)
    EMBEDDING_LOCAL_MAX_BATCH_TOKENS: int = Field(default=8192, ge=256, le=1_048_576)
    EMBEDDING_MAX_SEQ_LENGTH: int = Field(default=1024, ge=16, le=8192)
    EMBEDDING_CPU_THREADS: int | None = Field(default=None, ge=1, le=256)
    EMBEDDING_GPU_MEMORY_FRACTION: float | None = Field(default=None, ge=0.05, le=1.0)

    # --- Storage -------------------------------------------------------------
    STORAGE_PROVIDER: str = "local"
    # Local provider only: private directory outside any web root (``/storage/`` is git-ignored).
    STORAGE_LOCAL_ROOT: str = "storage"
    # Knowledge document uploads (Stage 3.3). Streamed to a private temp file, never held in memory.
    UPLOAD_MAX_BYTES: int = Field(default=25 * 1024 * 1024, ge=1024, le=512 * 1024 * 1024)
    # Every other request body (JSON, forms), including unauthenticated ones such as login. The upload
    # route is exempt: it streams to disk and enforces UPLOAD_MAX_BYTES itself.
    REQUEST_BODY_MAX_BYTES: int = Field(default=1024 * 1024, ge=1024, le=64 * 1024 * 1024)

    # --- Website crawler worker (Stage 3.4, ``python -m app.workers.crawler``) --
    # Lease a worker holds on a running job; extended at every page. A crashed worker's job is
    # taken over by another worker once the lease expires.
    CRAWLER_LEASE_SECONDS: int = Field(default=120, ge=30, le=3600)
    CRAWLER_POLL_SECONDS: float = Field(default=5.0, ge=0.5, le=300)

    # --- Content extraction worker (Stage 3.5, ``python -m app.workers.extractor``) --
    # Every input is parsed in a separate child process, killed after the timeout. Memory and
    # CPU limits are applied in the child on POSIX (Linux production); Windows has no rlimits.
    EXTRACTION_TIMEOUT_SECONDS: int = Field(default=120, ge=5, le=3600)
    EXTRACTION_MEMORY_LIMIT_MB: int = Field(default=1024, ge=128, le=16_384)
    EXTRACTION_MAX_PDF_PAGES: int = Field(default=1000, ge=1, le=10_000)
    EXTRACTION_MAX_TEXT_CHARS: int = Field(default=10_000_000, ge=10_000, le=100_000_000)
    EXTRACTION_LEASE_SECONDS: int = Field(default=300, ge=30, le=7200)
    EXTRACTION_POLL_SECONDS: float = Field(default=5.0, ge=0.5, le=300)

    # --- Chunking worker (Stage 3.6, ``python -m app.workers.chunker``) ------------
    # Defaults for new chunking runs; every run records the exact configuration (and its hash).
    # CHUNK_TOKENIZER counts the chunk sizes: "auto" = the embedding model's own tokenizer for
    # huggingface_local, otherwise the bundled "tiktoken/cl100k_base"; or name one explicitly
    # ("tiktoken/cl100k_base" or "huggingface/<repo>[@<revision>]").
    CHUNK_TOKENIZER: str = Field(
        default="auto",
        pattern=rf"^(auto|{TOKENIZER_NAME_PATTERN})$",
    )
    CHUNK_TARGET_TOKENS: int = Field(default=500, ge=50, le=8000)
    CHUNK_MAX_TOKENS: int = Field(default=700, ge=64, le=8000)
    CHUNK_MIN_TOKENS: int = Field(default=100, ge=1, le=4000)
    CHUNK_OVERLAP_TOKENS: int = Field(default=75, ge=0, le=2000)
    CHUNK_MAX_OVERLAP_RATIO: float = Field(default=0.2, ge=0, le=0.5)
    CHUNK_PARENT_MAX_TOKENS: int = Field(default=2000, ge=0, le=16_000)  # 0 = no parent chunks
    CHUNK_MAX_CHUNKS_PER_VERSION: int = Field(default=5000, ge=1, le=100_000)
    CHUNKING_LEASE_SECONDS: int = Field(default=300, ge=30, le=7200)
    CHUNKING_POLL_SECONDS: float = Field(default=5.0, ge=0.5, le=300)

    # --- Embedding worker (Stage 3.6, ``python -m app.workers.embedder``) -----------
    EMBEDDING_BATCH_SIZE: int = Field(default=64, ge=1, le=2048)
    EMBEDDING_BATCH_MAX_TOKENS: int = Field(default=100_000, ge=100, le=1_000_000)
    EMBEDDING_REQUESTS_PER_MINUTE: int = Field(default=300, ge=1, le=100_000)
    EMBEDDING_TOKENS_PER_MINUTE: int = Field(default=500_000, ge=100, le=100_000_000)
    EMBEDDING_REQUEST_TIMEOUT_SECONDS: float = Field(default=60.0, ge=1, le=600)
    EMBEDDING_MAX_ATTEMPTS: int = Field(default=4, ge=1, le=10)  # per batch, transient errors only
    # Hard limits per embedding job, checked before the first provider request.
    EMBEDDING_MAX_TOKENS_PER_JOB: int = Field(default=2_000_000, ge=1000, le=1_000_000_000)
    EMBEDDING_MAX_COST_PER_JOB: float | None = Field(default=None, ge=0)  # USD; needs a price
    EMBEDDING_PRICE_PER_MILLION_TOKENS: float | None = Field(default=None, ge=0)  # USD, for estimates
    EMBEDDING_LEASE_SECONDS: int = Field(default=300, ge=30, le=7200)
    EMBEDDING_POLL_SECONDS: float = Field(default=5.0, ge=0.5, le=300)

    # --- Stage 3.7: Qdrant indexing worker (python -m app.workers.indexer) ---
    INDEXING_BATCH_SIZE: int = Field(default=128, ge=1, le=1000)  # points per upsert request
    INDEXING_QDRANT_TIMEOUT_SECONDS: int = Field(default=30, ge=1, le=600)  # per write/read request
    INDEXING_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=10)  # per batch, for transient errors
    INDEXING_MAX_POINTS_PER_JOB: int = Field(default=200_000, ge=1, le=10_000_000)
    INDEXING_LEASE_SECONDS: int = Field(default=300, ge=30, le=7200)
    INDEXING_POLL_SECONDS: float = Field(default=5.0, ge=0.5, le=300)

    # --- Stage 3.8.2: retrieval audit (knowledge_retrieval_events) ---
    # Queries are never stored: only HMAC-SHA256(key, query) and the query's length. The key comes
    # from the environment only, at least 32 characters. Rows record the key id, so the key can be
    # rotated: set a new RETRIEVAL_AUDIT_HMAC_KEY / _KEY_ID and move the old pair into
    # RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS ("id:key,id:key") to keep matching older digests.
    RETRIEVAL_AUDIT_HMAC_KEY: SecretStr | None = None
    RETRIEVAL_AUDIT_HMAC_KEY_ID: str = Field(default="k1", pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS: SecretStr | None = None
    # True: a retrieval request cannot be served without its audit row (fail closed when no key).
    RETRIEVAL_AUDIT_REQUIRED: bool = True
    # Rows are append-only for this many days, then removable only by the controlled purge
    # (python -m scripts.purge_retrieval_events). The database refuses anything under 30 days.
    RETRIEVAL_AUDIT_RETENTION_DAYS: int = Field(default=90, ge=30, le=3650)

    # --- Stage 3.8.4: retrieval search (POST /knowledge/agents/{key}/retrieval/search) ---
    # Results per request (the caller's "limit"): default and maximum. The maximum is at most 20,
    # the number of chunk ids one audit row can record, so every returned chunk is audited.
    RETRIEVAL_DEFAULT_LIMIT: int = Field(default=5, ge=1, le=20)
    RETRIEVAL_MAX_LIMIT: int = Field(default=10, ge=1, le=20)
    # Bounded over-fetching: Qdrant is asked once for limit x multiplier candidates (at most
    # RETRIEVAL_MAX_CANDIDATES), because PostgreSQL may reject some of them. Never more than once.
    RETRIEVAL_CANDIDATE_MULTIPLIER: int = Field(default=4, ge=1, le=20)
    RETRIEVAL_MAX_CANDIDATES: int = Field(default=80, ge=1, le=500)
    # Searches one user may start per minute, across all API processes (counted from the audit rows);
    # 0 turns the limit off. Over it: 429 with Retry-After, audited as rate_limited.
    RETRIEVAL_USER_REQUESTS_PER_MINUTE: int = Field(default=30, ge=0, le=10_000)
    RETRIEVAL_QDRANT_TIMEOUT_SECONDS: int = Field(default=5, ge=1, le=60)  # one search request
    # The search is narrowed to the sources and documents the agent has live content rules for,
    # unless there are more ids than this (0: never narrow). Narrowing is not authorisation.
    RETRIEVAL_FILTER_MAX_IDS: int = Field(default=1000, ge=0, le=10_000)

    # --- Stage 3.8.5: context assembly (app.modules.rag.context, internal, no endpoint) ---
    # Token budget of one assembled context (the rendered text: wrapper, provenance lines and
    # excerpts). When the downstream model's input window is known, set CONTEXT_WINDOW_TOKENS:
    # the budget is then also at most window - CONTEXT_RESERVED_TOKENS (system instructions, the
    # user's message and the answer). No model window is assumed when it is unset.
    CONTEXT_MAX_TOKENS: int = Field(default=4000, ge=256, le=1_000_000)
    CONTEXT_WINDOW_TOKENS: int | None = Field(default=None, ge=1024, le=10_000_000)
    CONTEXT_RESERVED_TOKENS: int = Field(default=2000, ge=0, le=1_000_000)
    # Counts the budget: "tiktoken/cl100k_base" (bundled, exact, offline), a Hugging Face
    # tokenizer "huggingface/<repo>[@<revision>]" (read from the local cache only, never
    # downloaded by the API), or "estimate" (a conservative character-based estimate).
    # CONTEXT_TOKENIZER_FALLBACK: when the named tokenizer cannot be used, estimate instead
    # (the result says so) rather than returning a "tokenizer_unavailable" context.
    CONTEXT_TOKENIZER: str = Field(
        default="tiktoken/cl100k_base", pattern=rf"^(estimate|{TOKENIZER_NAME_PATTERN})$"
    )
    CONTEXT_TOKENIZER_FALLBACK: bool = True
    CONTEXT_ESTIMATE_CHARS_PER_TOKEN: float = Field(default=3.0, ge=1.0, le=6.0)
    # Near-duplicate detection: word shingles of this many words; a lower-ranked excerpt is
    # dropped when its shingles overlap a kept excerpt this much (Jaccard, or the share of its own
    # shingles found there) AND it adds no word that the kept excerpt lacks.
    CONTEXT_DEDUP_SHINGLE_WORDS: int = Field(default=5, ge=2, le=12)
    CONTEXT_DEDUP_JACCARD: float = Field(default=0.8, ge=0.5, le=1.0)
    CONTEXT_DEDUP_CONTAINMENT: float = Field(default=0.9, ge=0.5, le=1.0)
    # An excerpt that does not fit is cut at a sentence or word boundary (and marked truncated)
    # only if at least this many of its content tokens fit; otherwise it is left out.
    CONTEXT_TRUNCATION: bool = True
    CONTEXT_MIN_TRUNCATED_TOKENS: int = Field(default=64, ge=16, le=4000)
    # Input bounds: results per assembly and characters per excerpt (larger input is refused).
    CONTEXT_MAX_INPUT_RESULTS: int = Field(default=20, ge=1, le=200)
    CONTEXT_MAX_INPUT_CHARS: int = Field(default=50_000, ge=1000, le=1_000_000)

    # --- Stage 3.8.3: query embedding service (python -m app.workers.query_embedder) ---
    # A separate process loads the embedding model (EMBEDDING_*) once and embeds retrieval
    # queries; the API calls it over loopback HTTP and never loads a model. Both sides read these.
    # The service binds to this loopback host only; it refuses any other address.
    QUERY_EMBEDDING_HOST: str = "127.0.0.1"
    QUERY_EMBEDDING_PORT: int = Field(default=8090, ge=1024, le=65535)
    # Where the API reaches the service (a loopback http URL in this stage).
    QUERY_EMBEDDING_URL: str = "http://127.0.0.1:8090"
    # Shared secret (at least 32 characters) sent by the API as a bearer token on every request.
    # The service refuses to start without it; the API reports the service as unavailable.
    QUERY_EMBEDDING_SERVICE_TOKEN: SecretStr | None = None
    QUERY_EMBEDDING_MAX_QUERY_CHARS: int = Field(default=2000, ge=16, le=20_000)  # after normalising
    QUERY_EMBEDDING_MAX_REQUEST_BYTES: int = Field(default=16_384, ge=1024, le=1_048_576)
    # Requests admitted at once (one inference runs at a time; the rest wait). More get 429.
    QUERY_EMBEDDING_MAX_PENDING: int = Field(default=8, ge=1, le=256)
    QUERY_EMBEDDING_TIMEOUT_SECONDS: float = Field(default=10.0, ge=0.5, le=120)  # per query, in the service
    # Client side: connect + read limit for one call (more than the service's own timeout).
    QUERY_EMBEDDING_CLIENT_TIMEOUT_SECONDS: float = Field(default=15.0, ge=1, le=180)

    # --- Security ------------------------------------------------------------
    SECRET_KEY: SecretStr
    JWT_ALGORITHM: Literal["HS256", "HS384", "HS512"] = "HS256"
    JWT_ISSUER: str = "dsh-ai-brain"
    JWT_AUDIENCE: str = "dsh-ai-brain-api"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=15, ge=1, le=15)
    # Each refresh token lives this long; every refresh issues a new one (rotation).
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=7, ge=1, le=30)
    # Absolute cap on a login session, however often it is refreshed.
    SESSION_MAX_LIFETIME_DAYS: int = Field(default=30, ge=1, le=90)
    # Two tabs refreshing at once send the same token; the slower one finds it already rotated. A
    # token rotated this many seconds ago or less is accepted once more instead of ending the session
    # as stolen, but only while its replacement is the session's one live token. Off (0) by default:
    # turning it on means a copied token replayed within the window is not detected as theft.
    REFRESH_REUSE_GRACE_SECONDS: int = Field(default=0, ge=0, le=60)
    PASSWORD_MIN_LENGTH: int = Field(default=12, ge=8, le=64)

    # --- Refresh cookie ------------------------------------------------------
    REFRESH_COOKIE_NAME: str = "dsh_refresh"
    # Must be true outside local development (enforced for staging and production).
    COOKIE_SECURE: bool = True
    COOKIE_SAMESITE: Literal["strict", "lax"] = "strict"
    # Leave empty to bind the cookie to the API host only (recommended).
    COOKIE_DOMAIN: str | None = None

    # --- Login rate limiting (stored in PostgreSQL: works across instances) ---
    LOGIN_FAILURE_WINDOW_SECONDS: int = Field(default=900, ge=60, le=86_400)
    LOGIN_MAX_FAILURES_PER_EMAIL: int = Field(default=5, ge=1, le=100)
    LOGIN_MAX_FAILURES_PER_IP: int = Field(default=30, ge=1, le=10_000)

    @field_validator("RETRIEVAL_AUDIT_HMAC_KEY")
    @classmethod
    def _check_hmac_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 32:
            raise ValueError("RETRIEVAL_AUDIT_HMAC_KEY must be at least 32 characters")
        return value

    @field_validator("RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS")
    @classmethod
    def _check_previous_keys(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return value
        from app.modules.retrieval.hashing import parse_previous_keys

        parse_previous_keys(value.get_secret_value())  # raises ValueError without echoing a key
        return value

    @field_validator("QUERY_EMBEDDING_SERVICE_TOKEN")
    @classmethod
    def _check_service_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            raw = value.get_secret_value()
            if len(raw) < 32 or raw.lower() in _PLACEHOLDER_SECRETS:
                raise ValueError(
                    "QUERY_EMBEDDING_SERVICE_TOKEN must be a random value of at least 32 characters"
                )
        return value

    @field_validator("QUERY_EMBEDDING_HOST")
    @classmethod
    def _check_service_host(cls, value: str) -> str:
        if value.strip().lower() not in LOOPBACK_HOSTS:
            raise ValueError("QUERY_EMBEDDING_HOST must be a loopback address (127.0.0.1, ::1 or localhost)")
        return value.strip().lower()

    @field_validator("QUERY_EMBEDDING_URL")
    @classmethod
    def _check_service_url(cls, value: str) -> str:
        parts = urlsplit(value.strip())
        if parts.scheme != "http" or (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
            raise ValueError("QUERY_EMBEDDING_URL must be an http URL on a loopback host")
        if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
            raise ValueError("QUERY_EMBEDDING_URL must be scheme, host and port only")
        return value.strip().rstrip("/")

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [origin.strip().rstrip("/") for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("API_V1_PREFIX")
    @classmethod
    def _normalise_prefix(cls, value: str) -> str:
        return "/" + value.strip("/")

    @field_validator("LOG_LEVEL")
    @classmethod
    def _upper_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        return level

    @field_validator("DATABASE_URL")
    @classmethod
    def _check_database_url(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must use the postgresql+asyncpg:// scheme")
        return value

    @field_validator("QDRANT_URL")
    @classmethod
    def _check_qdrant_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("QDRANT_URL must start with http:// or https://")
        return value.rstrip("/")

    def _check_qdrant_endpoint(self) -> None:
        """Only trusted Qdrant endpoints: plain HTTP is accepted for this machine (loopback) and,
        outside production, for a single-label private service name (e.g. ``qdrant`` on a Docker
        network). Anything else must use TLS (https) and an API key."""
        parts = urlsplit(self.QDRANT_URL)
        host = (parts.hostname or "").lower()
        if not host:
            raise ValueError("QDRANT_URL has no host")
        loopback = host in LOOPBACK_HOSTS
        private_name = "." not in host and ":" not in host
        if parts.scheme == "http" and not loopback:
            if not private_name or self.APP_ENV is Environment.PRODUCTION:
                raise ValueError("QDRANT_URL must use https unless Qdrant runs on this machine")
        if not loopback and self.QDRANT_API_KEY is None:
            raise ValueError("QDRANT_API_KEY is required for a Qdrant server that is not on this machine")

    @field_validator(
        "QDRANT_API_KEY",
        "LLM_API_KEY",
        "EMBEDDING_API_KEY",
        "RETRIEVAL_AUDIT_HMAC_KEY",
        "RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS",
        "QUERY_EMBEDDING_SERVICE_TOKEN",
        mode="before",
    )
    @classmethod
    def _empty_secret_is_none(cls, value: object) -> object:
        # An empty "QDRANT_API_KEY=" line in .env means "not set", not an empty key.
        return None if value == "" else value

    @field_validator(
        "EMBEDDING_PROVIDER",
        "EMBEDDING_MODEL",
        "EMBEDDING_DIMENSIONS",
        "EMBEDDING_MODEL_REVISION",
        "EMBEDDING_CACHE_DIR",
        "EMBEDDING_CPU_THREADS",
        "EMBEDDING_GPU_MEMORY_FRACTION",
        "EMBEDDING_MAX_COST_PER_JOB",
        "EMBEDDING_PRICE_PER_MILLION_TOKENS",
        "CONTEXT_WINDOW_TOKENS",
        mode="before",
    )
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("COOKIE_DOMAIN", mode="before")
    @classmethod
    def _empty_domain_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("SECRET_KEY")
    @classmethod
    def _check_secret_key(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if len(raw) < 32 or raw.lower() in _PLACEHOLDER_SECRETS:
            raise ValueError("SECRET_KEY must be a random value of at least 32 characters")
        return value

    @model_validator(mode="after")
    def _check_production_safety(self) -> Self:
        self._check_qdrant_endpoint()
        if self.SESSION_MAX_LIFETIME_DAYS < self.REFRESH_TOKEN_EXPIRE_DAYS:
            raise ValueError("SESSION_MAX_LIFETIME_DAYS must be at least REFRESH_TOKEN_EXPIRE_DAYS")
        if self.APP_ENV in {Environment.STAGING, Environment.PRODUCTION} and not self.COOKIE_SECURE:
            raise ValueError("COOKIE_SECURE must be true in staging and production")
        if self.APP_ENV is Environment.PRODUCTION:
            if self.APP_DEBUG:
                raise ValueError("APP_DEBUG must be false in production")
            if "*" in self.CORS_ORIGINS:
                raise ValueError("Wildcard CORS origins are not allowed in production")
            if self.QDRANT_API_KEY is None:
                raise ValueError("QDRANT_API_KEY is required in production")
            if self.QDRANT_COLLECTION_PREFIX.startswith("test"):
                raise ValueError("QDRANT_COLLECTION_PREFIX must not start with 'test' in production")
            if self.EMBEDDING_PROVIDER == "fake":
                raise ValueError("The fake embedding provider is not allowed in production")
            if self.EMBEDDING_PROVIDER == "huggingface_local" and not self.EMBEDDING_MODEL_REVISION:
                raise ValueError("EMBEDDING_MODEL_REVISION (a commit hash) is required in production")
        if self.EMBEDDING_PROVIDER == "huggingface_local":
            if not self.EMBEDDING_MODEL or not self.EMBEDDING_DIMENSIONS:
                raise ValueError("huggingface_local needs EMBEDDING_MODEL and EMBEDDING_DIMENSIONS")
            if self.EMBEDDING_DTYPE != "float32" and self.EMBEDDING_DEVICE == "cpu":
                raise ValueError("EMBEDDING_DTYPE float16/bfloat16 needs a GPU; use float32 on cpu")
            if self.EMBEDDING_MAX_SEQ_LENGTH <= self.CHUNK_MAX_TOKENS:
                raise ValueError("EMBEDDING_MAX_SEQ_LENGTH must be larger than CHUNK_MAX_TOKENS")
            if self.EMBEDDING_LOCAL_MAX_BATCH_TOKENS < self.EMBEDDING_MAX_SEQ_LENGTH:
                raise ValueError("EMBEDDING_LOCAL_MAX_BATCH_TOKENS must be at least EMBEDDING_MAX_SEQ_LENGTH")
        if not self.CHUNK_MIN_TOKENS < self.CHUNK_TARGET_TOKENS <= self.CHUNK_MAX_TOKENS:
            raise ValueError(
                "Chunk sizes must satisfy CHUNK_MIN_TOKENS < CHUNK_TARGET_TOKENS <= CHUNK_MAX_TOKENS"
            )
        if self.CHUNK_OVERLAP_TOKENS >= self.CHUNK_MIN_TOKENS:
            raise ValueError("CHUNK_OVERLAP_TOKENS must be smaller than CHUNK_MIN_TOKENS")
        if self.CHUNK_OVERLAP_TOKENS > self.CHUNK_MAX_TOKENS * self.CHUNK_MAX_OVERLAP_RATIO:
            raise ValueError("CHUNK_OVERLAP_TOKENS exceeds CHUNK_MAX_OVERLAP_RATIO of CHUNK_MAX_TOKENS")
        if self.CHUNK_PARENT_MAX_TOKENS and self.CHUNK_PARENT_MAX_TOKENS <= self.CHUNK_MAX_TOKENS:
            raise ValueError("CHUNK_PARENT_MAX_TOKENS must be 0 or larger than CHUNK_MAX_TOKENS")
        if self.RETRIEVAL_DEFAULT_LIMIT > self.RETRIEVAL_MAX_LIMIT:
            raise ValueError("RETRIEVAL_DEFAULT_LIMIT must not exceed RETRIEVAL_MAX_LIMIT")
        if self.RETRIEVAL_MAX_CANDIDATES < self.RETRIEVAL_MAX_LIMIT:
            raise ValueError("RETRIEVAL_MAX_CANDIDATES must be at least RETRIEVAL_MAX_LIMIT")
        if self.CONTEXT_MAX_INPUT_RESULTS < self.RETRIEVAL_MAX_LIMIT:
            raise ValueError("CONTEXT_MAX_INPUT_RESULTS must be at least RETRIEVAL_MAX_LIMIT")
        if (
            self.CONTEXT_WINDOW_TOKENS is not None
            and self.CONTEXT_WINDOW_TOKENS - self.CONTEXT_RESERVED_TOKENS < 256
        ):
            raise ValueError("CONTEXT_WINDOW_TOKENS - CONTEXT_RESERVED_TOKENS must leave at least 256 tokens")
        return self

    @property
    def is_production(self) -> bool:
        return self.APP_ENV is Environment.PRODUCTION

    def sensitive_values(self) -> list[str]:
        """Raw secret strings that must never appear in log output."""
        values = [self.SECRET_KEY.get_secret_value()]
        db_password = urlsplit(self.DATABASE_URL.get_secret_value()).password
        if db_password:
            values += [db_password, unquote(db_password)]
        for secret in (
            self.QDRANT_API_KEY,
            self.LLM_API_KEY,
            self.EMBEDDING_API_KEY,
            self.RETRIEVAL_AUDIT_HMAC_KEY,
            self.QUERY_EMBEDDING_SERVICE_TOKEN,
        ):
            if secret is not None:
                values.append(secret.get_secret_value())
        if self.RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS is not None:
            raw = self.RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS.get_secret_value()
            values += [raw, *(item.partition(":")[2].strip() for item in raw.split(","))]
        return [v for v in values if len(v) >= 4]


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance (validated on first call)."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment
