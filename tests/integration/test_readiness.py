"""Readiness endpoint: real services, unreachable services, and controlled fakes."""

import asyncio
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.database.session import get_database
from app.integrations.qdrant.client import get_qdrant
from app.main import create_app

URL = "/api/v1/health/readiness"
UNREACHABLE_DATABASE_URL = "postgresql+asyncpg://nobody:wrong-password-123@127.0.0.1:1/nothing_test"
UNREACHABLE_QDRANT_URL = "http://127.0.0.1:1"


class _FakeDependency:
    def __init__(self, failure: BaseException | None = None, delay: float = 0) -> None:
        self.failure = failure
        self.delay = delay

    async def ping(self) -> None:
        await asyncio.sleep(self.delay)
        if self.failure:
            raise self.failure


@pytest.fixture
def fake_client(settings: Settings) -> Iterator[TestClient]:
    """App with a short check timeout; each test replaces the dependencies with fakes."""
    app = create_app(settings.model_copy(update={"READINESS_CHECK_TIMEOUT_SECONDS": 0.2}))
    with TestClient(app) as client:
        yield client


def _use(client: TestClient, database: _FakeDependency, qdrant: _FakeDependency) -> None:
    client.app.dependency_overrides[get_database] = lambda: database  # type: ignore[attr-defined]
    client.app.dependency_overrides[get_qdrant] = lambda: qdrant  # type: ignore[attr-defined]


def test_ready_when_all_dependencies_respond(fake_client: TestClient) -> None:
    _use(fake_client, _FakeDependency(), _FakeDependency())

    response = fake_client.get(URL)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert {name: c["status"] for name, c in body["checks"].items()} == {"postgres": "up", "qdrant": "up"}
    assert response.headers["Cache-Control"] == "no-store"


def test_database_down_returns_503_without_details(fake_client: TestClient) -> None:
    error = ConnectionRefusedError("connect to postgresql://u:SuperSecret@10.0.0.5 failed")
    _use(fake_client, _FakeDependency(failure=error), _FakeDependency())

    response = fake_client.get(URL)

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["postgres"] == {"status": "down", "latency_ms": None, "error": "unavailable"}
    assert body["checks"]["qdrant"]["status"] == "up"
    assert "SuperSecret" not in response.text and "10.0.0.5" not in response.text


def test_qdrant_down_returns_503(fake_client: TestClient) -> None:
    _use(fake_client, _FakeDependency(), _FakeDependency(failure=RuntimeError("401 Unauthorized")))

    response = fake_client.get(URL)

    assert response.status_code == 503
    assert response.json()["checks"]["qdrant"]["error"] == "unavailable"
    assert response.json()["checks"]["postgres"]["status"] == "up"


def test_slow_dependency_reports_timeout(fake_client: TestClient) -> None:
    _use(fake_client, _FakeDependency(delay=5), _FakeDependency())

    response = fake_client.get(URL)

    assert response.status_code == 503
    assert response.json()["checks"]["postgres"]["error"] == "timeout"


def test_liveness_stays_healthy_when_dependencies_are_down(unreachable_settings: Settings) -> None:
    with TestClient(create_app(unreachable_settings)) as client:
        assert client.get("/api/v1/health").status_code == 200

        response = client.get(URL)

    assert response.status_code == 503
    checks = response.json()["checks"]
    assert checks["postgres"]["status"] == "down"
    assert checks["qdrant"]["status"] == "down"
    assert "wrong-password-123" not in response.text


@pytest.mark.postgres
@pytest.mark.qdrant
def test_ready_with_real_services(client: TestClient) -> None:
    response = client.get(URL)

    assert response.status_code == 200, response.text
    checks = response.json()["checks"]
    assert checks["postgres"]["status"] == "up"
    assert checks["qdrant"]["status"] == "up"
    assert checks["postgres"]["latency_ms"] is not None


@pytest.mark.qdrant
def test_real_database_unavailable_scenario(settings: Settings) -> None:
    broken = settings.model_copy(update={"DATABASE_URL": SecretStr(UNREACHABLE_DATABASE_URL)})
    with TestClient(create_app(broken)) as client:
        response = client.get(URL)

    assert response.status_code == 503
    assert response.json()["checks"]["postgres"]["status"] == "down"
    assert response.json()["checks"]["qdrant"]["status"] == "up"


@pytest.mark.postgres
def test_real_qdrant_unavailable_scenario(settings: Settings) -> None:
    broken = settings.model_copy(update={"QDRANT_URL": UNREACHABLE_QDRANT_URL})
    with TestClient(create_app(broken)) as client:
        response = client.get(URL)

    assert response.status_code == 503
    assert response.json()["checks"]["qdrant"]["status"] == "down"
    assert response.json()["checks"]["postgres"]["status"] == "up"
