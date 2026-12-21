"""KMS rules that need no database: access decisions, file validation, audit redaction."""

from dataclasses import replace

import pytest

from app.core.exceptions import InvalidInputError
from app.modules.knowledge.access import AccessInputs, decide, effective_sensitivity
from app.modules.knowledge.audit import redact
from app.modules.knowledge.constants import (
    APPROVED_ONLY_STATUSES,
    VERSION_TRANSITIONS,
    AccessLevel,
    VersionStatus,
)
from app.modules.knowledge.service import StoredFile, validate_stored_file
from app.modules.users.permissions import INITIAL_ROLES, Permissions

ALLOWED = AccessInputs(
    agent_active=True,
    agent_max_sensitivity="internal",
    source_status="active",
    source_sensitivity="public",
    document_status="active",
    document_sensitivity="public",
    version_status="active",
    version_approval="approved",
    document_rule=None,
    source_rule="retrieve",
)


def test_source_rule_applies_when_everything_is_retrievable() -> None:
    assert decide(ALLOWED).level is AccessLevel.RETRIEVE


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"agent_active": False}, "agent_inactive"),
        ({"source_status": "pending_review"}, "source_not_active"),
        ({"source_status": "paused"}, "source_not_active"),
        ({"document_status": "registered"}, "document_not_active"),
        ({"document_status": "archived"}, "document_not_active"),
        ({"version_status": None, "version_approval": None}, "version_not_active"),
        ({"version_status": "superseded"}, "version_not_active"),
        ({"version_approval": "pending"}, "version_not_active"),
        ({"document_sensitivity": "confidential"}, "above_sensitivity_ceiling"),
        ({"source_sensitivity": "confidential"}, "above_sensitivity_ceiling"),
        ({"source_rule": None}, "no_rule"),
        ({"source_rule": "deny"}, "source_rule_deny"),
        ({"document_rule": "deny"}, "document_rule_deny"),
    ],
)
def test_denials(change: dict, reason: str) -> None:
    decision = decide(replace(ALLOWED, **change))
    assert (decision.level, decision.reason) == (AccessLevel.DENY, reason)
    assert not decision.allows_content and not decision.allows_metadata


def test_document_rule_overrides_source_rule_both_ways() -> None:
    assert (
        decide(replace(ALLOWED, source_rule="full", document_rule="metadata")).level is AccessLevel.METADATA
    )
    assert decide(replace(ALLOWED, source_rule="deny", document_rule="full")).level is AccessLevel.FULL


def test_restricted_needs_ceiling_and_document_rule() -> None:
    restricted = replace(ALLOWED, document_sensitivity="restricted", agent_max_sensitivity="restricted")
    assert decide(replace(restricted, source_rule="full")).reason == "restricted_needs_document_rule"
    assert decide(replace(restricted, document_rule="retrieve")).level is AccessLevel.RETRIEVE
    assert decide(replace(restricted, agent_max_sensitivity="confidential", document_rule="full")).reason == (
        "above_sensitivity_ceiling"
    )


def test_metadata_level_allows_metadata_only() -> None:
    decision = decide(replace(ALLOWED, source_rule="metadata"))
    assert decision.allows_metadata and not decision.allows_content


def test_effective_sensitivity_is_the_stricter_one() -> None:
    assert effective_sensitivity("public", "internal") == "internal"
    assert effective_sensitivity("restricted", "public") == "restricted"


def test_transitions_never_reach_approval_only_statuses_without_approval() -> None:
    # The only way into an approval-only status is from APPROVED onward (approval decided first).
    unapproved = {VersionStatus.REGISTERED, VersionStatus.PENDING_APPROVAL}
    for source in unapproved:
        reachable = VERSION_TRANSITIONS[source] & APPROVED_ONLY_STATUSES
        assert reachable <= {VersionStatus.APPROVED}  # approval itself, done by decide_approval
    assert VERSION_TRANSITIONS[VersionStatus.ARCHIVED] == frozenset()
    assert VersionStatus.ACTIVE in VERSION_TRANSITIONS[VersionStatus.INDEXED]
    assert all(VersionStatus.ACTIVE not in VERSION_TRANSITIONS[s] for s in VersionStatus if s != "indexed")


@pytest.mark.parametrize(
    "key",
    [
        "/abs/path.pdf",
        "../up.pdf",
        "a/../../b.pdf",
        "s3://bucket/x.pdf",
        "file:x",
        "a\\b.pdf",
        "a\nb.pdf",
        "",
    ],
)
def test_unsafe_storage_keys_are_rejected(key: str) -> None:
    with pytest.raises(InvalidInputError):
        validate_stored_file(StoredFile("local", key, "application/pdf", 1))


def test_file_type_and_name_rules() -> None:
    validate_stored_file(StoredFile("local", "knowledge/owner/guide.pdf", "application/pdf", 10, "guide.pdf"))
    for bad in (
        StoredFile("local", "x.sh", "application/x-sh", 1),
        StoredFile("local", "x.pdf", "application/pdf", -1),
        StoredFile("Local Disk", "x.pdf", "application/pdf", 1),
        StoredFile("local", "x.pdf", "application/pdf", 1, "../x.pdf"),
    ):
        with pytest.raises(InvalidInputError):
            validate_stored_file(bad)


def test_audit_redaction_drops_credentials_and_content() -> None:
    values = {
        "title": "Episode 17",
        "password": "x",
        "token": "y",
        "content": "full chunk text",
        "extracted_text": "whole document",
        "nested": {"transcript": "secret", "ok": 1},
        "long": "a" * 600,
    }
    safe = redact(values)
    assert safe["title"] == "Episode 17" and safe["nested"] == {"ok": 1}
    assert not {"password", "token", "content", "extracted_text"} & safe.keys()
    assert len(safe["long"]) == 501


def test_knowledge_approve_is_only_seeded_for_super_admin_and_owner() -> None:
    holders = {role for role, (_, perms) in INITIAL_ROLES.items() if Permissions.KNOWLEDGE_APPROVE in perms}
    assert holders == {"super_admin", "owner"}
