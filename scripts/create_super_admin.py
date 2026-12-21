"""Create the first super administrator (registration is otherwise admin-only).

Usage (from the backend folder, virtual environment active):

    python -m scripts.create_super_admin

Asks for email, name and password in the terminal (the password is never echoed, stored in
shell history or read from .env). Refuses to run if any super_admin already exists: later
admins are created through the API by an existing administrator.
"""

import asyncio
import getpass
import sys
from urllib.parse import urlsplit

from pydantic import ValidationError
from sqlalchemy import func, select

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.database.session import Database
from app.modules.users.models import Role, User, UserRole
from app.modules.users.permissions import SUPER_ADMIN_ROLE
from app.modules.users.schemas import UserCreate, UserResponse
from app.modules.users.service import create_user


def _ask(prompt: str) -> str:
    value = input(prompt).strip()
    if not value:
        sys.exit("Aborted: a value is required.")
    return value


async def _super_admin_exists(settings: Settings) -> bool:
    database = Database(settings)
    try:
        async with database.session_factory() as session:
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(User)
                    .join(UserRole, UserRole.user_id == User.id)
                    .join(Role, Role.id == UserRole.role_id)
                    .where(Role.name == SUPER_ADMIN_ROLE)
                )
            ).scalar_one()
            return count > 0
    finally:
        await database.dispose()


async def _create(settings: Settings, data: UserCreate) -> UserResponse:
    database = Database(settings)
    try:
        async with database.session_factory() as session:
            return await create_user(session, settings, actor=None, data=data, client=None)
    finally:
        await database.dispose()


def main() -> None:
    settings = get_settings()
    host = urlsplit(settings.DATABASE_URL.get_secret_value()).hostname
    print(f"Database host: {host}  (environment: {settings.APP_ENV.value})")
    if asyncio.run(_super_admin_exists(settings)):
        sys.exit("A super administrator already exists. Create further users through the API.")

    # Prompts run outside the event loop.
    email = _ask("Email: ")
    first_name = _ask("First name: ")
    last_name = _ask("Last name: ")
    password = getpass.getpass("Password (min 12 characters, not shown): ")
    if password != getpass.getpass("Repeat password: "):
        sys.exit("Aborted: the passwords do not match.")
    if input(f"Create super administrator {email} on {host}? [y/N] ").strip().lower() != "y":
        sys.exit("Aborted.")

    try:
        data = UserCreate(
            email=email,
            password=password,
            first_name=first_name,
            last_name=last_name,
            roles=[SUPER_ADMIN_ROLE],
            is_verified=True,
        )
        user = asyncio.run(_create(settings, data))
    except ValidationError as exc:
        sys.exit("Invalid input: " + "; ".join(e["msg"] for e in exc.errors()))
    except AppError as exc:
        reasons = "; ".join(d["message"] for d in exc.details or []) or exc.message
        sys.exit(f"Could not create the user: {reasons}")
    print(f"Created super administrator {user.email} ({user.id}).")


if __name__ == "__main__":
    main()
