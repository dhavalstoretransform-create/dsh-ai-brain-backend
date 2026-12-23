"""Stage 3.8.2 Part B (D5): HMAC-SHA256 of retrieval queries, key rotation, fail-closed, secrecy."""

import hashlib
import hmac
import logging
import unicodedata

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.modules.retrieval.hashing import AuditKeyMissingError, QueryHasher, parse_previous_keys
from tests.unit.test_config import make

KEY = "active-hmac-key-0123456789abcdef-XYZ"
OLD_KEY = "retired-hmac-key-0123456789abcdef-old"


def hasher(**overrides: object) -> QueryHasher:
    values: dict[str, object] = {"RETRIEVAL_AUDIT_HMAC_KEY": KEY, "RETRIEVAL_AUDIT_HMAC_KEY_ID": "k2"}
    return QueryHasher.from_settings(make(**(values | overrides)))


def test_digest_is_hmac_sha256_of_the_nfc_query_with_key_id_and_length() -> None:
    query = "How do I reset my password?"
    digest = hasher().digest(query)

    assert digest is not None
    assert digest.key_id == "k2"
    assert digest.chars == len(query)
    assert digest.hmac_hex == hmac.new(KEY.encode(), query.encode(), hashlib.sha256).hexdigest()
    assert len(digest.hmac_hex) == 64
    assert query not in repr(digest)


def test_digest_is_deterministic_and_key_dependent() -> None:
    a, b = hasher().digest("same query"), hasher().digest("same query")
    other = hasher(RETRIEVAL_AUDIT_HMAC_KEY="another-hmac-key-0123456789abcdef-Q").digest("same query")

    assert a == b
    assert other is not None and a is not None
    assert other.hmac_hex != a.hmac_hex
    assert a.hmac_hex != hashlib.sha256(b"same query").hexdigest()  # keyed, not a bare hash


def test_unicode_is_normalised_before_hashing() -> None:
    composed = "café"
    decomposed = unicodedata.normalize("NFD", composed)
    h = hasher()

    assert composed != decomposed
    assert h.digest(composed).hmac_hex == h.digest(decomposed).hmac_hex  # type: ignore[union-attr]


def test_rotation_matches_digests_made_under_a_previous_key() -> None:
    before = hasher(RETRIEVAL_AUDIT_HMAC_KEY=OLD_KEY, RETRIEVAL_AUDIT_HMAC_KEY_ID="k1")
    old = before.digest("rotate me")
    assert old is not None and old.key_id == "k1"

    after = hasher(RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS=f"k1:{OLD_KEY}")
    new = after.digest("rotate me")
    assert new is not None and new.key_id == "k2" and new.hmac_hex != old.hmac_hex

    assert after.matches("rotate me", "k1", old.hmac_hex)
    assert after.matches("rotate me", "k2", new.hmac_hex)
    assert not after.matches("something else", "k1", old.hmac_hex)
    assert not after.matches("rotate me", "k1", new.hmac_hex)  # digest under the wrong key id
    assert not after.matches("rotate me", "k0", old.hmac_hex)  # unknown key id
    assert not hasher().matches("rotate me", "k1", old.hmac_hex)  # retired key no longer listed


def test_active_key_id_cannot_also_be_a_previous_key() -> None:
    with pytest.raises(ValueError, match="also listed"):
        hasher(RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS=f"k2:{OLD_KEY}")


def test_missing_key_fails_closed_when_audit_is_required() -> None:
    required = QueryHasher.from_settings(make())
    assert not required.configured
    with pytest.raises(AuditKeyMissingError) as error:
        required.digest("anything")
    assert error.value.status_code == 503
    assert error.value.code == "retrieval_audit_unavailable"


def test_missing_key_gives_no_digest_when_audit_is_optional() -> None:
    optional = QueryHasher.from_settings(make(RETRIEVAL_AUDIT_REQUIRED=False))
    assert optional.digest("anything") is None


def test_audit_is_required_and_retention_is_90_days_by_default() -> None:
    settings = make()
    assert settings.RETRIEVAL_AUDIT_REQUIRED is True
    assert settings.RETRIEVAL_AUDIT_RETENTION_DAYS == 90
    assert settings.RETRIEVAL_AUDIT_HMAC_KEY is None


@pytest.mark.parametrize("days", [0, 29, 3651])
def test_retention_outside_bounds_is_rejected(days: int) -> None:
    with pytest.raises(ValidationError):
        make(RETRIEVAL_AUDIT_RETENTION_DAYS=days)


def test_empty_key_means_not_configured() -> None:
    assert make(RETRIEVAL_AUDIT_HMAC_KEY="").RETRIEVAL_AUDIT_HMAC_KEY is None


def test_short_key_is_rejected_without_echoing_it() -> None:
    short = "short-secret-value"
    with pytest.raises(ValidationError) as error:
        make(RETRIEVAL_AUDIT_HMAC_KEY=short)
    assert "RETRIEVAL_AUDIT_HMAC_KEY" in str(error.value)
    assert short not in str(error.value)


@pytest.mark.parametrize("key_id", ["K1", "-k", "", "k" * 33, "k 1"])
def test_bad_key_id_is_rejected(key_id: str) -> None:
    with pytest.raises(ValidationError):
        make(RETRIEVAL_AUDIT_HMAC_KEY=KEY, RETRIEVAL_AUDIT_HMAC_KEY_ID=key_id)


def test_previous_keys_are_parsed() -> None:
    parsed = parse_previous_keys(f" k0:{OLD_KEY} , k-old_1:{KEY},")
    assert parsed == {"k0": OLD_KEY.encode(), "k-old_1": KEY.encode()}


@pytest.mark.parametrize(
    "raw",
    [
        OLD_KEY,  # no id
        f"K0:{OLD_KEY}",  # bad id
        "k0:too-short-secret",
        f"k0:{OLD_KEY},k0:{KEY}",  # duplicate id
    ],
)
def test_bad_previous_keys_are_rejected_without_echoing_secrets(raw: str) -> None:
    with pytest.raises(ValueError) as error:
        parse_previous_keys(raw)
    for secret in (OLD_KEY, KEY, "too-short-secret"):
        assert secret not in str(error.value)
    with pytest.raises(ValidationError) as settings_error:
        make(RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS=raw)
    for secret in (OLD_KEY, KEY, "too-short-secret"):
        assert secret not in str(settings_error.value)


def test_secrets_never_appear_in_repr_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    settings: Settings = make(
        RETRIEVAL_AUDIT_HMAC_KEY=KEY, RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS=f"k0:{OLD_KEY}"
    )
    h = QueryHasher.from_settings(settings)
    caplog.set_level(logging.DEBUG)
    logging.getLogger("test").info("settings=%r hasher=%r %s", settings, h, h)
    h.digest("query")

    for text in (repr(settings), repr(h), str(h), caplog.text, str(settings.model_dump())):
        assert KEY not in text
        assert OLD_KEY not in text
