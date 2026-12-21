"""API schemas for users and roles. Responses never include password hashes or token data."""

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
RoleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
PermissionCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Password = Annotated[str, Field(min_length=1, max_length=128)]


class _Request(BaseModel):
    # Unknown fields (e.g. "password_hash", "is_active" on create) are rejected, not ignored.
    model_config = ConfigDict(extra="forbid")


class UserCreate(_Request):
    email: EmailStr = Field(max_length=320)
    password: Password
    first_name: Name
    last_name: Name
    roles: list[RoleName] = Field(default_factory=lambda: ["member"], min_length=1, max_length=10)
    is_verified: bool = False


class UserUpdate(_Request):
    email: EmailStr | None = Field(default=None, max_length=320)
    first_name: Name | None = None
    last_name: Name | None = None
    roles: list[RoleName] | None = Field(default=None, min_length=1, max_length=10)
    is_verified: bool | None = None


class UserStatusUpdate(_Request):
    is_active: bool


class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    is_active: bool
    is_verified: bool
    roles: list[str]
    last_login_at: datetime | None
    created_at: datetime
    updated_at: datetime


class UserPage(BaseModel):
    items: list[UserResponse]
    total: int
    page: int
    page_size: int


class RoleResponse(BaseModel):
    name: str
    description: str
    is_system: bool
    permissions: list[str]


class RolePermissionsUpdate(_Request):
    permissions: list[PermissionCode] = Field(max_length=100)
