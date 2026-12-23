"""Start the API for the frontend's end-to-end tests, on a throwaway local database.

Usage (from the backend folder; the frontend's Playwright config runs this for you):

    E2E_USER_PASSWORD=... python -m scripts.e2e_server --port 8011 --cors-origin http://localhost:5174

Safety, in this order, before anything touches a database:
* DATABASE_URL from .env is ignored (in development it may point at Neon). The URL is built
  from the local docker compose values (POSTGRES_USER / PASSWORD / PORT / DB) and always
  targets 127.0.0.1 and a database named "<POSTGRES_DB>_e2e_test". E2E_DATABASE_URL may
  override it, under the same rule.
* The script refuses to run unless the host is local and the name ends with "_e2e_test".
* SECRET_KEY is random for each run, so tokens from one run are useless in the next.

Each run drops and recreates that database, applies every migration and seeds one user per
role, so results do not depend on earlier runs or on anyone's personal account.
"""

import argparse
import asyncio
import os
import secrets
import sys
from urllib.parse import quote, urlsplit

from dotenv import dotenv_values

LOCAL_HOSTS = {"localhost", "127.0.0.1"}
DB_SUFFIX = "_e2e_test"

# Deterministic accounts. Emails use example.com (reserved, RFC 2606); the password comes from the caller.
E2E_USERS: list[tuple[str, str, bool]] = [
    ("e2e.super_admin@example.com", "super_admin", True),
    ("e2e.owner@example.com", "owner", True),
    ("e2e.admin@example.com", "admin", True),
    ("e2e.member@example.com", "member", True),
    ("e2e.coach@example.com", "coach", True),
    ("e2e.disabled@example.com", "member", False),
    ("e2e.ratelimit@example.com", "member", True),
]


def _database_url(local: dict[str, str]) -> str:
    if url := os.environ.get("E2E_DATABASE_URL"):
        return url
    user = local.get("POSTGRES_USER", "dsh_app")
    password = quote(local.get("POSTGRES_PASSWORD", ""), safe="")
    port = local.get("POSTGRES_PORT", "5433")
    name = local.get("POSTGRES_DB", "dsh_ai_brain") + DB_SUFFIX
    return f"postgresql+asyncpg://{user}:{password}@127.0.0.1:{port}/{name}"


def _check_safe(url: str) -> str:
    parts = urlsplit(url)
    name = parts.path.lstrip("/")
    if parts.hostname not in LOCAL_HOSTS or not name.endswith(DB_SUFFIX):
        sys.exit(f"Refusing to run: the E2E database must be on localhost and end with '{DB_SUFFIX}'.")
    return name


async def _recreate_database(url: str, name: str) -> None:
    import asyncpg

    parts = urlsplit(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    admin_dsn = parts._replace(path="/postgres").geturl()
    connection = await asyncpg.connect(admin_dsn)
    try:
        quoted = '"' + name.replace('"', '""') + '"'
        await connection.execute(f"DROP DATABASE IF EXISTS {quoted} WITH (FORCE)")
        await connection.execute(f"CREATE DATABASE {quoted}")
    finally:
        await connection.close()


async def _seed(password: str) -> None:
    from sqlalchemy import update

    from app.core.config import get_settings
    from app.database.session import Database
    from app.modules.users.models import User
    from app.modules.users.schemas import UserCreate
    from app.modules.users.service import create_user

    settings = get_settings()
    database = Database(settings)
    try:
        async with database.session_factory() as session:
            for email, role, active in E2E_USERS:
                first = role.replace("_", " ").title()
                data = UserCreate(
                    email=email,
                    password=password,
                    first_name=first,
                    last_name="Tester",
                    roles=[role],
                    is_verified=True,
                )
                user = await create_user(session, settings, actor=None, data=data, client=None)
                if not active:
                    await session.execute(update(User).where(User.id == user.id).values(is_active=False))
            await session.commit()
    finally:
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--cors-origin", default="http://localhost:5174")
    args = parser.parse_args()

    password = os.environ.get("E2E_USER_PASSWORD", "")
    if len(password) < 12:
        sys.exit("Set E2E_USER_PASSWORD (at least 12 characters) for the seeded test accounts.")

    local = {k: v for k, v in dotenv_values(".env").items() if v}
    url = _database_url(local)
    name = _check_safe(url)

    # Environment variables take precedence over .env, so nothing below can reach Neon.
    os.environ.update(
        {
            "APP_ENV": "test",
            "APP_DEBUG": "false",
            "DATABASE_URL": url,
            "SECRET_KEY": secrets.token_urlsafe(48),
            "CORS_ORIGINS": args.cors_origin,
            "QDRANT_URL": f"http://127.0.0.1:{local.get('QDRANT_HTTP_PORT', '6333')}",
            "QDRANT_API_KEY": local.get("QDRANT_API_KEY", ""),
            "LLM_API_KEY": "",
            # Real browser cookie attributes. Browsers accept Secure cookies from http://localhost.
            "COOKIE_SECURE": "true",
            "COOKIE_SAMESITE": "strict",
            # Low threshold so the rate-limit journey is quick; high per-IP limit for the rest.
            "LOGIN_MAX_FAILURES_PER_EMAIL": os.environ.get("E2E_LOGIN_MAX_FAILURES_PER_EMAIL", "3"),
            "LOGIN_MAX_FAILURES_PER_IP": "1000",
            "DATABASE_CONNECT_TIMEOUT_SECONDS": "5",
            "READINESS_CHECK_TIMEOUT_SECONDS": "3",
        }
    )

    print(f"E2E database: 127.0.0.1/{name} (recreated)", flush=True)
    asyncio.run(_recreate_database(url, name))

    from alembic.config import Config

    from alembic import command

    config = Config("alembic.ini")
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")
    asyncio.run(_seed(password))
    print(f"Seeded {len(E2E_USERS)} E2E accounts. API on http://localhost:{args.port}", flush=True)

    import uvicorn

    from app.main import create_app

    uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
