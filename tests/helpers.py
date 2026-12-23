"""Helpers for database-backed API tests (local *_test database only, see conftest.py)."""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import Database
from app.modules.audit.models import AuditLog
from app.modules.users.models import User
from app.modules.users.permissions import INITIAL_ROLES
from app.modules.users.schemas import UserCreate, UserResponse
from app.modules.users.service import create_user

ORIGIN = "http://localhost:5173"
CSRF_HEADERS = {"Origin": ORIGIN, "X-CSRF-Protection": "1"}
PASSWORD = "correct-horse-battery-staple"


async def reset_database(session: AsyncSession) -> None:
    """Remove all users/sessions/audit rows and restore the seeded role permissions."""
    await session.execute(
        # knowledge_vector_collections has no foreign key to users, so CASCADE does not reach it.
        text(
            "TRUNCATE users, refresh_tokens, login_attempts, audit_logs, user_roles, "
            "knowledge_vector_collections CASCADE"
        )
    )
    await session.execute(text("DELETE FROM role_permissions"))
    for role, (_, permissions) in INITIAL_ROLES.items():
        await session.execute(
            text(
                "INSERT INTO role_permissions (id, role_id, permission_id) "
                "SELECT gen_random_uuid(), r.id, p.id FROM roles r, permissions p "
                "WHERE r.name = :role AND p.code = ANY(:codes)"
            ),
            {"role": role, "codes": [str(p) for p in permissions]},
        )
    await session.commit()


class ApiHelper:
    def __init__(self, client: TestClient, app: FastAPI) -> None:
        self.client = client
        self.app = app

    # --- database access, run on the app's own event loop ---------------------------

    def run(self, fn: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
        async def _call() -> Any:
            database: Database = self.app.state.database
            async with database.session_factory() as session:
                return await fn(session)

        return self.client.portal.call(_call)  # type: ignore[union-attr]

    def create_user(
        self,
        email: str,
        *,
        roles: list[str] | None = None,
        password: str = PASSWORD,
        is_active: bool = True,
    ) -> UserResponse:
        data = UserCreate(
            email=email, password=password, first_name="Test", last_name="User", roles=roles or ["member"]
        )

        async def _create(session: AsyncSession) -> UserResponse:
            user = await create_user(session, self.app.state.settings, actor=None, data=data, client=None)
            if not is_active:
                await session.execute(update(User).where(User.id == user.id).values(is_active=False))
                await session.commit()
            return user

        return self.run(_create)

    def audit_events(self) -> list[tuple[str, dict[str, Any]]]:
        async def _events(session: AsyncSession) -> list[tuple[str, dict[str, Any]]]:
            rows = await session.execute(
                select(AuditLog.event_type, AuditLog.details).order_by(AuditLog.created_at)
            )
            return [(event, details) for event, details in rows.all()]

        return self.run(_events)

    def scalar(self, sql: str, **params: Any) -> Any:
        async def _scalar(session: AsyncSession) -> Any:
            value = (await session.execute(text(sql), params)).scalar()
            await session.commit()  # so UPDATE ... RETURNING statements take effect
            return value

        return self.run(_scalar)

    # --- HTTP -------------------------------------------------------------------------

    def login(self, email: str, password: str = PASSWORD, **headers: str) -> httpx.Response:
        return self.client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
            headers={**CSRF_HEADERS, **headers},
        )

    def login_token(self, email: str, password: str = PASSWORD) -> str:
        response = self.login(email, password)
        assert response.status_code == 200, response.text
        return response.json()["access_token"]

    def refresh(self, cookie: str | None = None, **headers: str) -> httpx.Response:
        return self.client.post(
            "/api/v1/auth/refresh", headers={**CSRF_HEADERS, **self._cookie(cookie), **headers}
        )

    def logout(self, cookie: str | None = None) -> httpx.Response:
        return self.client.post("/api/v1/auth/logout", headers={**CSRF_HEADERS, **self._cookie(cookie)})

    def _cookie(self, value: str | None) -> dict[str, str]:
        # An explicit Cookie header replaces the client's cookie jar for that request.
        name = self.app.state.settings.REFRESH_COOKIE_NAME
        return {"Cookie": f"{name}={value}"} if value is not None else {}

    def get(self, path: str, token: str, **kwargs: Any) -> httpx.Response:
        return self.client.get(path, headers={"Authorization": f"Bearer {token}"}, **kwargs)

    def send(self, method: str, path: str, token: str, **kwargs: Any) -> httpx.Response:
        return self.client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)

    def refresh_cookie(self) -> str | None:
        return self.client.cookies.get(self.app.state.settings.REFRESH_COOKIE_NAME)
