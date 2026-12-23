"""API schemas for agent administration (Stage 3.8.2 Part B). Requests forbid unknown fields.

Responses describe configuration only: no document text, no chunk content, no secrets.
"""

import uuid
from datetime import datetime

from pydantic import AwareDatetime, BaseModel

from app.modules.knowledge.constants import AccessLevel, SensitivityLevel
from app.modules.knowledge.schemas import Reason, _Request


class AgentStateChange(_Request):
    reason: Reason = ""


class SensitivityCeilingUpdate(_Request):
    max_sensitivity_level: SensitivityLevel
    reason: Reason = ""


class AccessRuleSet(_Request):
    """A rule for exactly one source or one document; replaces an existing rule for that target."""

    source_id: uuid.UUID | None = None
    document_id: uuid.UUID | None = None
    access_level: AccessLevel
    reason: Reason = ""
    expires_at: AwareDatetime | None = None


class AgentRoleGrant(_Request):
    reason: Reason = ""


class RoleSummary(BaseModel):
    id: uuid.UUID
    name: str


class AgentResponse(BaseModel):
    id: uuid.UUID
    agent_code: str
    registry_key: str | None
    name: str
    description: str
    is_active: bool
    max_sensitivity_level: SensitivityLevel
    access_rule_count: int
    roles: list[RoleSummary]
    activation_prerequisites_met: bool
    activation_problems: list[str]  # empty for an active agent
    created_at: datetime
    updated_at: datetime


class AccessRuleResponse(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    source_id: uuid.UUID | None
    document_id: uuid.UUID | None
    access_level: AccessLevel
    is_allowed: bool
    reason: str
    expires_at: datetime | None
    granted_by_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class AgentRoleResponse(BaseModel):
    role: RoleSummary
    reason: str
    granted_by_id: uuid.UUID | None
    created_at: datetime
