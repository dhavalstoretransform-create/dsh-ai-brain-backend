"""API schemas for agent administration (Stage 3.8.2 Part B). Requests forbid unknown fields.

Responses describe configuration only: no document text, no chunk content, no secrets.
"""

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, Field, StrictBool, StrictInt, StringConstraints

from app.modules.knowledge.constants import AccessLevel, SensitivityLevel
from app.modules.knowledge.schemas import Reason, _Request

# The database CHECK constraints on knowledge_agents (agent_code_format, registry_key_format).
AGENT_CODE_PATTERN = r"^[A-Z][A-Z0-9_]{1,31}$"
REGISTRY_KEY_PATTERN = r"^[a-z][a-z0-9_]{1,48}$"
MAX_AGENT_METADATA_KEYS = 20

MetadataKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
MetadataText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class AgentCreate(_Request):
    """A new agent record. It is always created inactive, with a ``public`` sensitivity ceiling,
    no access rules and no role mappings: ``is_active`` and ``max_sensitivity_level`` are not
    accepted (unknown fields are rejected). Widening it afterwards goes through the existing
    routes, each of which needs ``knowledge.approve``."""

    agent_code: Annotated[str, StringConstraints(pattern=AGENT_CODE_PATTERN)]
    registry_key: Annotated[str, StringConstraints(pattern=REGISTRY_KEY_PATTERN)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    # Flat labels only (for example purpose, benchmark_only); no nested structures.
    metadata: dict[MetadataKey, StrictBool | StrictInt | MetadataText] = Field(
        default_factory=dict, max_length=MAX_AGENT_METADATA_KEYS
    )
    reason: Reason = ""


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
