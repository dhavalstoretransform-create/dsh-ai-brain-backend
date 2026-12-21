"""Database layer behaviour that needs no running PostgreSQL."""

import logging
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError, register_exception_handlers
from app.core.logging import JsonFormatter, SecretScrubbingFormatter, TextFormatter
from app.database.errors import register_database_exception_handlers
from app.database.session import Database, get_database, transaction


def test_creating_database_does_not_connect(unreachable_settings: Settings) -> None:
    # The URL points at a closed port: construction must still succeed without I/O.
    database = Database(unreachable_settings)

    assert database.engine.pool.checkedout() == 0


def test_pool_uses_configured_limits(settings: Settings) -> None:
    pool = Database(settings).engine.pool

    assert pool.size() == settings.DATABASE_POOL_SIZE  # type: ignore[attr-defined]
    assert pool._max_overflow == settings.DATABASE_MAX_OVERFLOW  # type: ignore[attr-defined]
    assert pool._timeout == settings.DATABASE_POOL_TIMEOUT_SECONDS  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_transaction_commits_on_success() -> None:
    session = AsyncMock()

    async with transaction(session):
        pass

    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.anyio
async def test_transaction_rolls_back_on_error() -> None:
    session = AsyncMock()

    with pytest.raises(RuntimeError):
        async with transaction(session):
            raise RuntimeError("boom")

    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


def test_get_database_without_lifespan_is_service_unavailable() -> None:
    request = type("Req", (), {"app": FastAPI()})()

    with pytest.raises(ServiceUnavailableError):
        get_database(request)  # type: ignore[arg-type]


def _error_app() -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    register_database_exception_handlers(app)

    @app.get("/down")
    async def down() -> None:
        raise OperationalError("SELECT secret_column FROM t", {"p": "secret-param"}, ConnectionError("x"))

    @app.get("/duplicate")
    async def duplicate() -> None:
        raise IntegrityError("INSERT INTO users", {"email": "a@b.c"}, Exception("duplicate key"))

    @app.get("/refused")
    async def refused() -> None:
        raise ConnectionRefusedError("connect call failed ('127.0.0.1', 5433)")

    return TestClient(app, raise_server_exceptions=False)


def test_connection_errors_map_to_503_without_internal_details() -> None:
    client = _error_app()

    for path in ("/down", "/refused"):
        response = client.get(path)
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "5"
        assert response.json()["error"]["code"] == "service_unavailable"
        assert "secret" not in response.text
        assert "5433" not in response.text


def test_integrity_errors_map_to_409() -> None:
    response = _error_app().get("/duplicate")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert "a@b.c" not in response.text


@pytest.mark.parametrize("inner", [TextFormatter(), JsonFormatter()])
def test_log_output_never_contains_registered_secrets(inner: logging.Formatter) -> None:
    formatter = SecretScrubbingFormatter(inner, ["s3cr3t-db-pass"])
    record = logging.LogRecord(
        "test",
        logging.ERROR,
        __file__,
        1,
        "connect failed for postgresql://u:s3cr3t-db-pass@db/x",
        None,
        None,
    )
    record.request_id = None

    output = formatter.format(record)
    assert "s3cr3t-db-pass" not in output
    assert "[REDACTED]" in output
