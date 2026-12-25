import pytest
from pydantic import ValidationError

from app.core.config import Environment, Settings

VALID = {
    "SECRET_KEY": "x" * 40,
    "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/db",
    "QDRANT_URL": "http://localhost:6333",
    "COOKIE_SECURE": True,  # the test run sets COOKIE_SECURE=false in the environment
}


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, **{**VALID, **overrides})  # type: ignore[arg-type]


def test_app_env_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment that forgets APP_ENV must fail at startup, not run with development relaxations."""
    monkeypatch.delenv("APP_ENV", raising=False)
    with pytest.raises(ValidationError, match="APP_ENV"):
        make()
    assert make(APP_ENV="production", QDRANT_API_KEY="k" * 32).is_production


def test_defaults_and_secret_masking() -> None:
    settings = make()

    assert settings.APP_NAME == "DSH AI Brain"
    assert settings.API_V1_PREFIX == "/api/v1"
    assert "x" * 40 not in repr(settings)  # secrets never appear in repr/logs


def test_cors_origins_are_parsed_from_comma_separated_string() -> None:
    settings = make(CORS_ORIGINS="http://a.test, http://b.test/")

    assert settings.CORS_ORIGINS == ["http://a.test", "http://b.test"]


@pytest.mark.parametrize("secret", ["short", "change-me"])
def test_weak_secret_key_is_rejected(secret: str) -> None:
    with pytest.raises(ValidationError):
        make(SECRET_KEY=secret)


def test_sync_database_driver_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make(DATABASE_URL="postgresql://u:p@localhost/db")


def test_debug_is_rejected_in_production() -> None:
    with pytest.raises(ValidationError):
        make(APP_ENV=Environment.PRODUCTION, APP_DEBUG=True)


def test_wildcard_cors_is_rejected_in_production() -> None:
    with pytest.raises(ValidationError):
        make(APP_ENV=Environment.PRODUCTION, CORS_ORIGINS="*")


def test_database_pool_defaults() -> None:
    settings = make()

    assert settings.DATABASE_POOL_SIZE == 5
    assert settings.DATABASE_MAX_OVERFLOW == 10


def test_invalid_qdrant_url_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make(QDRANT_URL="localhost:6333")


def test_empty_qdrant_api_key_means_not_set() -> None:
    assert make(QDRANT_API_KEY="").QDRANT_API_KEY is None


def test_qdrant_api_key_is_required_in_production() -> None:
    with pytest.raises(ValidationError):
        make(APP_ENV=Environment.PRODUCTION, QDRANT_API_KEY="")
    assert make(APP_ENV=Environment.PRODUCTION, QDRANT_API_KEY="k" * 32).is_production


def test_sensitive_values_include_database_password_and_keys() -> None:
    settings = make(
        DATABASE_URL="postgresql+asyncpg://u:pa%40ss-word@localhost:5432/db",
        QDRANT_API_KEY="qdrant-key-123",
    )

    values = settings.sensitive_values()
    assert {"pa%40ss-word", "pa@ss-word", "qdrant-key-123", "x" * 40} <= set(values)


@pytest.mark.parametrize("environment", [Environment.STAGING, Environment.PRODUCTION])
def test_insecure_cookies_are_refused_outside_development(environment: Environment) -> None:
    with pytest.raises(ValidationError, match="COOKIE_SECURE"):
        make(APP_ENV=environment, COOKIE_SECURE=False, QDRANT_API_KEY="k" * 32)


def test_access_tokens_cannot_live_longer_than_15_minutes() -> None:
    with pytest.raises(ValidationError):
        make(ACCESS_TOKEN_EXPIRE_MINUTES=60)


def test_session_lifetime_must_cover_one_refresh_token() -> None:
    with pytest.raises(ValidationError, match="SESSION_MAX_LIFETIME_DAYS"):
        make(REFRESH_TOKEN_EXPIRE_DAYS=14, SESSION_MAX_LIFETIME_DAYS=7)


def test_empty_cookie_domain_means_host_only() -> None:
    assert make(COOKIE_DOMAIN="").COOKIE_DOMAIN is None
