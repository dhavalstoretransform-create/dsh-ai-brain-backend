"""Stage 3.2 source schemas and lifecycle rules (no database)."""

import pytest
from pydantic import ValidationError

from app.modules.knowledge.constants import REVIEWED_SOURCE_STATUSES, SOURCE_TRANSITIONS, SourceStatus
from app.modules.knowledge.schemas import SourceCreate, SourceStatusChange, SourceUpdate

VALID = {
    "name": "Website",
    "source_type": "website",
    "base_url": "https://doctorsarahhensley.com/",
    "trust_level": "official",
    "ingestion_method": "web_crawl",
}


def test_valid_registration_defaults() -> None:
    data = SourceCreate.model_validate(VALID)
    assert data.sensitivity_level == "internal" and data.metadata == {} and data.description == ""


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 201},
        {"source_type": "rss"},
        {"ingestion_method": "scrape_everything"},
        {"base_url": "x" * 2049},
        {"slug": "UPPER"},
        {"status": "active"},
        {"created_by_id": "00000000-0000-0000-0000-000000000000"},
        {"metadata": {"": 1}},
        {"metadata": {"k" * 65: 1}},
        {"metadata": {"blob": "x" * 9000}},
    ],
)
def test_invalid_registration(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SourceCreate.model_validate({**VALID, **overrides})


@pytest.mark.parametrize("field", ["status", "slug", "id", "created_by_id", "updated_by_id", "created_at"])
def test_update_rejects_protected_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        SourceUpdate.model_validate({field: "x"})


def test_update_tracks_only_sent_fields() -> None:
    data = SourceUpdate.model_validate({"description": "d", "owner_user_id": None})
    assert data.model_fields_set == {"description", "owner_user_id"}


def test_status_change_requires_a_known_status() -> None:
    with pytest.raises(ValidationError):
        SourceStatusChange.model_validate({"status": "deleted"})


def test_transition_table_never_skips_review() -> None:
    assert set(SOURCE_TRANSITIONS) == set(SourceStatus)
    for status, targets in SOURCE_TRANSITIONS.items():
        assert status not in targets
    # Only an approved (or paused) source can become active; nothing returns from archived.
    assert {s for s, t in SOURCE_TRANSITIONS.items() if SourceStatus.ACTIVE in t} == {
        SourceStatus.APPROVED,
        SourceStatus.PAUSED,
    }
    assert SourceStatus.ACTIVE not in SOURCE_TRANSITIONS[SourceStatus.PENDING_REVIEW]
    assert SOURCE_TRANSITIONS[SourceStatus.ARCHIVED] == frozenset()
    assert SourceStatus.PENDING_REVIEW not in REVIEWED_SOURCE_STATUSES


def test_status_reason_boundary_500_ok_501_rejected() -> None:
    assert SourceStatusChange.model_validate({"status": "rejected", "reason": "r" * 500}).reason == "r" * 500
    with pytest.raises(ValidationError):
        SourceStatusChange.model_validate({"status": "rejected", "reason": "r" * 501})


def test_reason_whitespace_is_trimmed_before_the_length_check() -> None:
    padded = "  " + "r" * 500 + "  "
    assert SourceStatusChange.model_validate({"status": "rejected", "reason": padded}).reason == "r" * 500


def test_reason_limit_matches_audit_truncation() -> None:
    from app.modules.knowledge.audit import _MAX_VALUE_LENGTH
    from app.modules.knowledge.schemas import MAX_REASON_LENGTH

    assert MAX_REASON_LENGTH <= _MAX_VALUE_LENGTH
