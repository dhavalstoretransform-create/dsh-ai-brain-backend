"""Stage 3.8.6 ``AgentCreate`` request schema: what a new agent may and may not carry."""

import re

import pytest
from pydantic import ValidationError
from sqlalchemy import CheckConstraint

from app.modules.knowledge.agent_schemas import (
    AGENT_CODE_PATTERN,
    REGISTRY_KEY_PATTERN,
    AgentCreate,
)
from app.modules.knowledge.models import KnowledgeAgent

VALID = {"agent_code": "RETRIEVAL_EVAL", "registry_key": "retrieval_eval", "name": "Retrieval Evaluation"}


def test_valid_request() -> None:
    req = AgentCreate.model_validate(
        VALID | {"metadata": {"purpose": "evaluation", "benchmark_only": True, "n": 3}}
    )
    assert req.description == "" and req.reason == ""
    assert req.metadata == {"purpose": "evaluation", "benchmark_only": True, "n": 3}


@pytest.mark.parametrize(
    "field",
    ["is_active", "max_sensitivity_level", "id", "roles", "access_rules", "created_by_id", "updated_by_id"],
)
def test_state_and_grant_fields_are_not_accepted(field: str) -> None:
    with pytest.raises(ValidationError):
        AgentCreate.model_validate(VALID | {field: True})


def test_patterns_equal_the_database_constraints() -> None:
    checks = {
        str(c.name): str(c.sqltext)
        for c in KnowledgeAgent.__table__.constraints
        if isinstance(c, CheckConstraint)
    }
    code_check = next(v for k, v in checks.items() if k.endswith("agent_code_format"))
    key_check = next(v for k, v in checks.items() if k.endswith("registry_key_format"))
    assert AGENT_CODE_PATTERN in code_check
    assert REGISTRY_KEY_PATTERN in key_check


@pytest.mark.parametrize("code", ["RETRIEVAL_EVAL", "AB", "A1_2", "A" + "B" * 31])
def test_valid_codes(code: str) -> None:
    assert re.fullmatch(AGENT_CODE_PATTERN, code)
    AgentCreate.model_validate(VALID | {"agent_code": code})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("agent_code", "retrieval_eval"),
        ("agent_code", "A"),
        ("agent_code", "A" * 33),
        ("agent_code", "A-B"),
        ("registry_key", "Retrieval"),
        ("registry_key", "r"),
        ("registry_key", "r-e"),
        ("registry_key", "r" * 50),
        ("name", " "),
        ("name", "n" * 101),
        ("description", "d" * 2001),
        ("metadata", {"Key": "v"}),
        ("metadata", {"k": {"nested": 1}}),
        ("metadata", {"k": None}),
        ("metadata", {"k": 1.5}),
        ("metadata", {"k": "v" * 201}),
        ("metadata", {f"k{i}": 1 for i in range(21)}),
    ],
)
def test_invalid_values(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        AgentCreate.model_validate(VALID | {field: value})
