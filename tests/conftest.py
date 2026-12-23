"""Test configuration.

Safety: tests never use DATABASE_URL / QDRANT_URL from the developer's .env. Service
targets are built here and always point at 127.0.0.1 and at a database whose name ends
in "_test" (created by docker/postgres/init). Override with TEST_DATABASE_URL,
TEST_QDRANT_URL, TEST_QDRANT_API_KEY; the same guard applies.

Tests marked ``postgres`` / ``qdrant`` need the docker compose services. They are
skipped when a service is unreachable, unless REQUIRE_SERVICES=1 (then they fail).
"""

import asyncio
import os
from urllib.parse import quote, urlsplit

import pytest
from dotenv import dotenv_values

_LOCAL_HOSTS = {"localhost", "127.0.0.1"}
_local_env = {k: v for k, v in dotenv_values(".env").items() if v}


def _test_database_url() -> str:
    if url := os.environ.get("TEST_DATABASE_URL"):
        return url
    user = _local_env.get("POSTGRES_USER", "dsh_app")
    password = quote(_local_env.get("POSTGRES_PASSWORD", "not-configured"), safe="")
    port = _local_env.get("POSTGRES_PORT", "5433")
    database = _local_env.get("POSTGRES_DB", "dsh_ai_brain")
    return f"postgresql+asyncpg://{user}:{password}@127.0.0.1:{port}/{database}_test"


def _assert_safe_targets(database_url: str, qdrant_url: str) -> None:
    db = urlsplit(database_url)
    if db.hostname not in _LOCAL_HOSTS or not db.path.rstrip("/").endswith("_test"):
        raise pytest.UsageError("Refusing to run: test database must be on localhost and end with '_test'")
    if urlsplit(qdrant_url).hostname not in _LOCAL_HOSTS:
        raise pytest.UsageError("Refusing to run: test Qdrant must be on localhost")


TEST_DATABASE_URL = _test_database_url()
TEST_QDRANT_URL = os.environ.get(
    "TEST_QDRANT_URL", f"http://127.0.0.1:{_local_env.get('QDRANT_HTTP_PORT', '6333')}"
)
TEST_QDRANT_API_KEY = os.environ.get("TEST_QDRANT_API_KEY", _local_env.get("QDRANT_API_KEY", ""))
_assert_safe_targets(TEST_DATABASE_URL, TEST_QDRANT_URL)

# Set before the app is imported; environment variables take precedence over .env.
os.environ.update(
    {
        "APP_ENV": "test",
        "SECRET_KEY": "test-secret-key-that-is-long-enough-0123456789",
        "DATABASE_URL": TEST_DATABASE_URL,
        "QDRANT_URL": TEST_QDRANT_URL,
        "QDRANT_API_KEY": TEST_QDRANT_API_KEY,
        "CORS_ORIGINS": "http://localhost:5173",
        "DATABASE_CONNECT_TIMEOUT_SECONDS": "3",
        "READINESS_CHECK_TIMEOUT_SECONDS": "3",
        "LLM_API_KEY": "",
        # Stage 3.6: a developer's .env may configure a local model (huggingface_local); tests
        # never load a model or fetch a tokenizer: no provider, bundled tokenizer, offline hub.
        "EMBEDDING_PROVIDER": "",
        "EMBEDDING_MODEL": "",
        "EMBEDDING_DIMENSIONS": "",
        "EMBEDDING_MODEL_REVISION": "",
        "EMBEDDING_API_KEY": "",
        "EMBEDDING_ALLOW_DOWNLOAD": "false",
        "CHUNK_TOKENIZER": "tiktoken/cl100k_base",
        # TestClient talks plain http to "testserver": a Secure cookie would never be sent back.
        "COOKIE_SECURE": "false",
    }
)

from collections.abc import Callable, Coroutine, Iterator  # noqa: E402
from contextlib import ExitStack  # noqa: E402
from typing import TYPE_CHECKING, Any  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import Settings, get_settings  # noqa: E402
from app.database.session import Database  # noqa: E402
from app.integrations.qdrant.client import QdrantConnection  # noqa: E402
from app.main import create_app  # noqa: E402

if TYPE_CHECKING:
    from tests.helpers import ApiHelper

UNREACHABLE_DATABASE_URL = "postgresql+asyncpg://nobody:wrong-password-123@127.0.0.1:1/nothing_test"
UNREACHABLE_QDRANT_URL = "http://127.0.0.1:1"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def settings() -> Settings:
    return get_settings()


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def _service_reachable(check: Coroutine[Any, Any, None]) -> bool:
    try:
        asyncio.run(check)
    except Exception:  # noqa: BLE001
        return False
    return True


async def _ping_postgres(settings: Settings) -> None:
    database = Database(settings)
    try:
        async with asyncio.timeout(5):
            await database.ping()
    finally:
        await database.dispose()


async def _ping_qdrant(settings: Settings) -> None:
    qdrant = QdrantConnection(settings)
    try:
        async with asyncio.timeout(5):
            await qdrant.ping()
    finally:
        await qdrant.close()


def _require(name: str, available: bool) -> None:
    if available:
        return
    message = f"{name} is not reachable (start it with: docker compose up -d)"
    if os.environ.get("REQUIRE_SERVICES") == "1":
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture(scope="session")
def postgres_available() -> bool:
    return _service_reachable(_ping_postgres(get_settings()))


@pytest.fixture(scope="session")
def qdrant_available() -> bool:
    return _service_reachable(_ping_qdrant(get_settings()))


@pytest.fixture(autouse=True)
def _skip_without_services(request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("postgres"):
        _require("PostgreSQL", request.getfixturevalue("postgres_available"))
    if request.node.get_closest_marker("qdrant"):
        _require("Qdrant", request.getfixturevalue("qdrant_available"))


@pytest.fixture(scope="session")
def migrated_database(postgres_available: bool) -> None:
    """Apply every Alembic migration to the (local, *_test) database once per run."""
    _require("PostgreSQL", postgres_available)
    from alembic.config import Config

    from alembic import command

    config = Config("alembic.ini")
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")


@pytest.fixture
def make_api(settings: Settings, migrated_database: None) -> Iterator[Callable[..., "ApiHelper"]]:
    """Factory: ``make_api(LOGIN_MAX_FAILURES_PER_EMAIL=2)`` starts an app with setting overrides
    on a freshly reset test database."""
    from tests.helpers import ApiHelper, reset_database

    with ExitStack() as stack:

        def _make(**overrides: Any) -> ApiHelper:
            app = create_app(settings.model_copy(update=overrides))
            client = stack.enter_context(TestClient(app))
            helper = ApiHelper(client, app)
            helper.run(reset_database)
            return helper

        yield _make


@pytest.fixture
def api(make_api: Callable[..., "ApiHelper"]) -> "ApiHelper":
    return make_api()


@pytest.fixture
def unreachable_settings(settings: Settings) -> Settings:
    """Settings whose PostgreSQL and Qdrant point at a closed local port."""
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        **{
            **settings.model_dump(),
            "DATABASE_URL": UNREACHABLE_DATABASE_URL,
            "QDRANT_URL": UNREACHABLE_QDRANT_URL,
            "QDRANT_API_KEY": "unreachable-test-key",
            "SECRET_KEY": settings.SECRET_KEY.get_secret_value(),
        },
    )
