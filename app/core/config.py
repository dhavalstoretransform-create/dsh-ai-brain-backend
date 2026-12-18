"""Application settings.

All configuration comes from environment variables (optionally loaded from a
local ``.env`` file). Settings are validated once at startup so the process
fails fast on missing or unsafe configuration instead of failing at runtime.
"""

from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Self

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

    # --- Vector store --------------------------------------------------------
    QDRANT_URL: str | None = None
    QDRANT_API_KEY: SecretStr | None = None

    # --- LLM / embeddings ----------------------------------------------------
    LLM_PROVIDER: str | None = None
    LLM_API_KEY: SecretStr | None = None
    LLM_MODEL: str | None = None
    EMBEDDING_PROVIDER: str | None = None
    EMBEDDING_MODEL: str | None = None

    # --- Storage -------------------------------------------------------------
    STORAGE_PROVIDER: str = "local"

    # --- Security ------------------------------------------------------------
    SECRET_KEY: SecretStr
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=15, gt=0, le=60)
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=7, gt=0, le=30)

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

    @field_validator("SECRET_KEY")
    @classmethod
    def _check_secret_key(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if len(raw) < 32 or raw.lower() in _PLACEHOLDER_SECRETS:
            raise ValueError("SECRET_KEY must be a random value of at least 32 characters")
        return value

    @model_validator(mode="after")
    def _check_production_safety(self) -> Self:
        if self.APP_ENV is Environment.PRODUCTION:
            if self.APP_DEBUG:
                raise ValueError("APP_DEBUG must be false in production")
            if "*" in self.CORS_ORIGINS:
                raise ValueError("Wildcard CORS origins are not allowed in production")
        return self

    @property
    def is_production(self) -> bool:
        return self.APP_ENV is Environment.PRODUCTION


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance (validated on first call)."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment
