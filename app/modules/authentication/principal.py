"""The authenticated caller, as loaded from the database for the current request."""

import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    is_verified: bool
    last_login_at: datetime | None
    roles: frozenset[str]
    permissions: frozenset[str]
    session_id: uuid.UUID  # refresh-token family of the access token used for this request

    def has_permission(self, *codes: str) -> bool:
        """True only if the user holds every listed permission."""
        return all(code in self.permissions for code in codes)

    def has_role(self, *names: str) -> bool:
        """True if the user holds at least one listed role."""
        return bool(self.roles.intersection(names))
