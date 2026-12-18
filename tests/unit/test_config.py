import pytest
from pydantic import ValidationError

from app.core.config import Environment, Settings

VALID = {
    "SECRET_KEY": "x" * 40,
    "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/db",
}


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, **{**VALID, **overrides})  # type: ignore[arg-type]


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
