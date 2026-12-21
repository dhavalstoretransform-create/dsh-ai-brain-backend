"""Alembic environment.

The database URL comes from application settings (DATABASE_URL), never from alembic.ini,
and target metadata comes from app.database.registry so autogenerate sees every model.
"""

import asyncio
from logging.config import fileConfig
from typing import Any

from sqlalchemy import pool
from sqlalchemy.engine import URL, Connection
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context
from app.core.config import get_settings
from app.database.registry import Base
from app.database.url import split_database_url

config = context.config
# Programmatic callers (the test suite) set configure_logger=False to keep their logging setup.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> tuple[URL, dict[str, Any]]:
    """The settings URL without libpq-only parameters, plus the connect args they imply (e.g. ssl)."""
    return split_database_url(get_settings().DATABASE_URL.get_secret_value())


def run_migrations_offline() -> None:
    """Emit SQL to stdout without connecting (alembic upgrade head --sql)."""
    context.configure(
        url=_database_url()[0],
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    settings = get_settings()
    url, url_connect_args = _database_url()
    engine = create_async_engine(
        url,
        poolclass=pool.NullPool,
        hide_parameters=True,
        connect_args={**url_connect_args, "timeout": settings.DATABASE_CONNECT_TIMEOUT_SECONDS},
    )
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
