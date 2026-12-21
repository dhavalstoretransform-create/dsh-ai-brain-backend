"""PostgreSQL engine, session factory, request sessions and transactions.

Lifecycle
---------
* ``Database`` is created in the FastAPI lifespan (``app.main``) and stored on
  ``app.state.database``. Nothing connects at import time, and creating the
  engine does not open a connection either: the pool connects on first use.
* ``Database.dispose()`` runs at shutdown and closes every pooled connection.

Transactions
------------
* ``get_db_session`` gives each request its own ``AsyncSession``. The session is
  always closed at the end of the request; anything not committed is rolled back.
* Services make writes atomic with ``async with transaction(session): ...``,
  which commits on success and rolls back on any exception.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.database.url import split_database_url


class Database:
    def __init__(self, settings: Settings) -> None:
        url, url_connect_args = split_database_url(settings.DATABASE_URL.get_secret_value())
        self._engine: AsyncEngine = create_async_engine(
            url,
            pool_size=settings.DATABASE_POOL_SIZE,
            max_overflow=settings.DATABASE_MAX_OVERFLOW,
            pool_timeout=settings.DATABASE_POOL_TIMEOUT_SECONDS,
            pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
            pool_pre_ping=True,  # transparently replace connections dropped by the server
            echo=False,  # never log SQL with bound parameters
            hide_parameters=True,  # keep parameter values out of exception messages
            connect_args={
                **url_connect_args,  # e.g. ssl from ?sslmode=... (hosted providers such as Neon)
                "timeout": settings.DATABASE_CONNECT_TIMEOUT_SECONDS,
                "command_timeout": settings.DATABASE_STATEMENT_TIMEOUT_SECONDS,
                "server_settings": {
                    "application_name": f"{settings.APP_NAME} ({settings.APP_ENV.value})",
                    "statement_timeout": str(int(settings.DATABASE_STATEMENT_TIMEOUT_SECONDS * 1000)),
                },
            },
        )
        self._session_factory = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        return self._session_factory

    async def ping(self) -> None:
        """Run ``SELECT 1``. Raises on failure; callers bound it with ``asyncio.timeout``."""
        async with self._engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        await self._engine.dispose()


def get_database(request: Request) -> Database:
    database: Database | None = getattr(request.app.state, "database", None)
    if database is None:  # lifespan did not run (misconfigured server or test)
        raise ServiceUnavailableError()
    return database


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, closed (and rolled back if uncommitted) at the end."""
    async with get_database(request).session_factory() as session:
        yield session


@asynccontextmanager
async def transaction(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Commit on success, roll back on any exception (including cancellation)."""
    try:
        yield session
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
