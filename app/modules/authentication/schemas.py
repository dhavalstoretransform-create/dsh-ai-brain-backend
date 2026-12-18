from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class Role(StrEnum):
    """Platform roles. Extend deliberately; every role must be documented in SECURITY_ARCHITECTURE.md."""

    ADMIN = "admin"
    EDITOR = "editor"  # manages knowledge sources
    MEMBER = "member"  # uses chat and agents


class Principal(BaseModel):
    """The authenticated caller, derived from a verified access token."""

    model_config = ConfigDict(frozen=True)

    subject: str
    roles: frozenset[Role]

    def has_any_role(self, *roles: Role) -> bool:
        return bool(self.roles.intersection(roles))
