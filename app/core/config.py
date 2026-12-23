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


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # --- Application ---------------------------------------------------------
    APP_NAME: str = "DSH AI Brain"
    APP_VERSION: str = "1.0.0"
    APP_ENV: Environment = Environment.DEVELOPMENT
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

    # --- Health checks -------------------------------------------------------
    READINESS_CHECK_TIMEOUT_SECONDS: float = Field(default=3.0, gt=0, le=30)

    # --- LLM / embeddings ----------------------------------------------------
    LLM_PROVIDER: str | None = None
    LLM_API_KEY: SecretStr | None = None
    LLM_MODEL: str | None = None
    EMBEDDING_PROVIDER: str | None = None
    EMBEDDING_MODEL: str | None = None

    # --- Storage -------------------------------------------------------------
    STORAGE_PROVIDER: str = "local"
    # Local provider only: private directory outside any web root (``/storage/`` is git-ignored).
    STORAGE_LOCAL_ROOT: str = "storage"
    # Knowledge document uploads (Stage 3.3). Streamed to a private temp file, never held in memory.
    UPLOAD_MAX_BYTES: int = Field(default=25 * 1024 * 1024, ge=1024, le=512 * 1024 * 1024)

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

    @field_validator("QDRANT_API_KEY", "LLM_API_KEY", mode="before")
    @classmethod
    def _empty_secret_is_none(cls, value: object) -> object:
        # An empty "QDRANT_API_KEY=" line in .env means "not set", not an empty key.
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
        for secret in (self.QDRANT_API_KEY, self.LLM_API_KEY):
            if secret is not None:
                values.append(secret.get_secret_value())
        return [v for v in values if len(v) >= 4]


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance (validated on first call)."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment
