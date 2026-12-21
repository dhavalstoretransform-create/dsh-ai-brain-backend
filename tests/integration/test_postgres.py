"""Real PostgreSQL (docker compose) connectivity and session lifecycle."""

from collections.abc import AsyncIterator, Iterator
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.session import Database, get_db_session, transaction
from app.main import create_app

pytestmark = [pytest.mark.postgres, pytest.mark.anyio]

TABLE = "stage1_session_lifecycle_test"


@pytest.fixture
async def database(settings: Settings) -> AsyncIterator[Database]:
    db = Database(settings)
    async with db.engine.begin() as conn:
        await conn.execute(text(f"DROP TABLE IF EXISTS {TABLE}"))
        await conn.execute(text(f"CREATE TABLE {TABLE} (id int PRIMARY KEY)"))
    yield db
    async with db.engine.begin() as conn:
        await conn.execute(text(f"DROP TABLE IF EXISTS {TABLE}"))
    await db.dispose()


async def _count(db: Database) -> int:
    async with db.session_factory() as session:
        return (await session.execute(text(f"SELECT count(*) FROM {TABLE}"))).scalar_one()


async def test_ping_and_connected_to_test_database(database: Database) -> None:
    await database.ping()
    async with database.session_factory() as session:
        name = (await session.execute(text("SELECT current_database()"))).scalar_one()

    assert name.endswith("_test")


async def test_transaction_commit_persists(database: Database) -> None:
    async with database.session_factory() as session, transaction(session):
        await session.execute(text(f"INSERT INTO {TABLE} (id) VALUES (1)"))

    assert await _count(database) == 1


async def test_transaction_rolls_back_on_error(database: Database) -> None:
    with pytest.raises(RuntimeError):
        async with database.session_factory() as session, transaction(session):
            await session.execute(text(f"INSERT INTO {TABLE} (id) VALUES (2)"))
            raise RuntimeError("business rule failed")

    assert await _count(database) == 0


async def test_uncommitted_work_is_discarded_when_session_closes(database: Database) -> None:
    async with database.session_factory() as session:
        await session.execute(text(f"INSERT INTO {TABLE} (id) VALUES (3)"))
        # no commit

    assert await _count(database) == 0
    assert database.engine.pool.checkedout() == 0  # connection returned to the pool


@pytest.fixture
def app_client(settings: Settings) -> Iterator[tuple[TestClient, FastAPI]]:
    app = create_app(settings)

    @app.get("/_test/db-name")
    async def db_name(session: Annotated[AsyncSession, Depends(get_db_session)]) -> dict[str, str]:
        return {"database": (await session.execute(text("SELECT current_database()"))).scalar_one()}

    with TestClient(app) as client:
        yield client, app


def test_request_session_dependency_and_pool_release(app_client: tuple[TestClient, FastAPI]) -> None:
    client, app = app_client

    for _ in range(3):
        response = client.get("/_test/db-name")
        assert response.status_code == 200
        assert response.json()["database"].endswith("_test")

    assert app.state.database.engine.pool.checkedout() == 0
