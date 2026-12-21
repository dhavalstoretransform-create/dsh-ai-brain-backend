"""Agent registry and permission boundaries.

Agents are declared as configuration, not code with free access. Each agent
lists exactly which knowledge collections and tools it may use; everything
else is denied. The orchestrator (added later) must call ``ensure_*`` before
every retrieval or tool call.
"""

from pydantic import BaseModel, ConfigDict, Field

from app.core.exceptions import NotFoundError, PermissionDeniedError


class AgentConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str = Field(pattern=r"^[a-z][a-z0-9_]{1,48}$")
    display_name: str
    instructions: str
    knowledge_collections: frozenset[str] = frozenset()
    allowed_tools: frozenset[str] = frozenset()
    # Role names (stored in PostgreSQL, see app.modules.users). Empty = nobody (deny by default).
    allowed_roles: frozenset[str] = frozenset()
    enabled: bool = True


class AgentRegistry:
    def __init__(self) -> None:
        self._agents: dict[str, AgentConfig] = {}

    def register(self, config: AgentConfig) -> None:
        if config.key in self._agents:
            raise ValueError(f"Agent '{config.key}' is already registered")
        self._agents[config.key] = config

    def get(self, key: str) -> AgentConfig:
        agent = self._agents.get(key)
        if agent is None or not agent.enabled:
            raise NotFoundError("Agent not found.")
        return agent

    def list_for_roles(self, roles: frozenset[str]) -> list[AgentConfig]:
        return [a for a in self._agents.values() if a.enabled and a.allowed_roles & roles]

    @staticmethod
    def ensure_tool_allowed(agent: AgentConfig, tool: str) -> None:
        if tool not in agent.allowed_tools:
            raise PermissionDeniedError(f"Agent is not permitted to use tool '{tool}'.")

    @staticmethod
    def ensure_collection_allowed(agent: AgentConfig, collection: str) -> None:
        if collection not in agent.knowledge_collections:
            raise PermissionDeniedError("Agent is not permitted to read this knowledge source.")
