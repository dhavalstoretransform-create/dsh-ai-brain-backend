import pytest

from app.core.exceptions import NotFoundError, PermissionDeniedError
from app.modules.agents.registry import AgentConfig, AgentRegistry
from app.modules.authentication.schemas import Role


def _sales_agent(**overrides: object) -> AgentConfig:
    values: dict[str, object] = {
        "key": "sales",
        "display_name": "Sales Agent",
        "instructions": "Answer product and pricing questions.",
        "knowledge_collections": frozenset({"products"}),
        "allowed_tools": frozenset({"search_knowledge"}),
        "allowed_roles": frozenset({Role.MEMBER}),
    }
    return AgentConfig(**{**values, **overrides})  # type: ignore[arg-type]


def test_permissions_are_deny_by_default() -> None:
    agent = _sales_agent()

    AgentRegistry.ensure_tool_allowed(agent, "search_knowledge")
    AgentRegistry.ensure_collection_allowed(agent, "products")
    with pytest.raises(PermissionDeniedError):
        AgentRegistry.ensure_tool_allowed(agent, "send_email")
    with pytest.raises(PermissionDeniedError):
        AgentRegistry.ensure_collection_allowed(agent, "finance")


def test_registry_lookup_and_role_filtering() -> None:
    registry = AgentRegistry()
    registry.register(_sales_agent())
    registry.register(_sales_agent(key="owner", display_name="Owner", allowed_roles=frozenset({Role.ADMIN})))

    assert registry.get("sales").display_name == "Sales Agent"
    assert [a.key for a in registry.list_for_roles(frozenset({Role.MEMBER}))] == ["sales"]
    with pytest.raises(ValueError):
        registry.register(_sales_agent())


def test_disabled_or_unknown_agent_is_not_found() -> None:
    registry = AgentRegistry()
    registry.register(_sales_agent(enabled=False))

    with pytest.raises(NotFoundError):
        registry.get("sales")
    with pytest.raises(NotFoundError):
        registry.get("missing")
