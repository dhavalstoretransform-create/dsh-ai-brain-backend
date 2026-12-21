"""API schemas for authentication. Refresh tokens never appear here: they travel only in cookies."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.modules.authentication.principal import AuthenticatedUser

Password = Annotated[str, Field(min_length=1, max_length=128)]


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr = Field(max_length=320)
    password: Password  # no strength rules here: only at creation / change


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: Password
    new_password: Password


class CurrentUserResponse(BaseModel):
    id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    is_verified: bool
    last_login_at: datetime | None
    roles: list[str]
    permissions: list[str]

    @classmethod
    def from_principal(cls, user: AuthenticatedUser) -> "CurrentUserResponse":
        return cls(
            id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            is_verified=user.is_verified,
            last_login_at=user.last_login_at,
            roles=sorted(user.roles),
            permissions=sorted(user.permissions),
        )


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - OAuth2 token type
    expires_in: int  # seconds
    user: CurrentUserResponse
