"""HMAC-SHA256 of retrieval queries for the audit log (Stage 3.8.2, D5).

The query text is never stored. The audit row keeps ``HMAC-SHA256(key, NFC(query))`` as hex, the
id of the key that produced it, and the query's character count. Identical queries made under the
same key produce the same digest, so repeated or abusive queries can be grouped without anyone
being able to read them back; without the key, a digest cannot be checked against guesses.

Rotation: the active key and id come from ``RETRIEVAL_AUDIT_HMAC_KEY`` / ``_KEY_ID``. Retired
keys stay in ``RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS`` ("id:key,id:key") so that a query can still be
matched against rows written before the rotation (``QueryHasher.matches``).

Secrets never leave this module: no method returns a key, ``repr`` hides them, and errors name
the setting, never its value.
"""

import hashlib
import hmac
import re
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.core.exceptions import ServiceUnavailableError

if TYPE_CHECKING:
    from app.core.config import Settings

KEY_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MIN_KEY_LENGTH = 32


class AuditKeyMissingError(ServiceUnavailableError):
    """Retrieval audit is required but no HMAC key is configured: refuse to serve (fail closed)."""

    code = "retrieval_audit_unavailable"
    message = "Retrieval is unavailable: the retrieval audit is not configured."


def parse_previous_keys(raw: str) -> dict[str, bytes]:
    """``"k0:secret,k-old:secret"`` -> ``{"k0": b"secret", ...}``. Errors never include a secret."""
    keys: dict[str, bytes] = {}
    for position, item in enumerate(filter(None, (part.strip() for part in raw.split(","))), start=1):
        key_id, sep, secret = item.partition(":")
        if not sep or not KEY_ID_PATTERN.match(key_id):
            raise ValueError(f"RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS entry {position} must be 'id:key'")
        if len(secret) < MIN_KEY_LENGTH:
            raise ValueError(
                f"RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS key '{key_id}' is shorter than 32 characters"
            )
        if key_id in keys:
            raise ValueError(f"RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS repeats key id '{key_id}'")
        keys[key_id] = secret.encode()
    return keys


def _canonical(query: str) -> bytes:
    return unicodedata.normalize("NFC", query).encode("utf-8")


@dataclass(frozen=True, slots=True)
class QueryDigest:
    key_id: str
    hmac_hex: str
    chars: int


@dataclass(frozen=True, slots=True)
class QueryHasher:
    key_id: str | None
    _key: bytes | None = field(default=None, repr=False)
    _previous: dict[str, bytes] = field(default_factory=dict, repr=False)
    required: bool = True

    @classmethod
    def from_settings(cls, settings: "Settings") -> "QueryHasher":
        key = settings.RETRIEVAL_AUDIT_HMAC_KEY
        previous = settings.RETRIEVAL_AUDIT_HMAC_PREVIOUS_KEYS
        parsed = parse_previous_keys(previous.get_secret_value()) if previous else {}
        if key is not None and settings.RETRIEVAL_AUDIT_HMAC_KEY_ID in parsed:
            raise ValueError("RETRIEVAL_AUDIT_HMAC_KEY_ID is also listed as a previous key")
        return cls(
            key_id=settings.RETRIEVAL_AUDIT_HMAC_KEY_ID if key is not None else None,
            _key=key.get_secret_value().encode() if key is not None else None,
            _previous=parsed,
            required=settings.RETRIEVAL_AUDIT_REQUIRED,
        )

    @property
    def configured(self) -> bool:
        return self._key is not None

    def digest(self, query: str) -> QueryDigest | None:
        """The digest with the active key. ``None`` only when audit is optional and no key is set;
        raises ``AuditKeyMissingError`` when audit is required and no key is set."""
        if self._key is None or self.key_id is None:
            if self.required:
                raise AuditKeyMissingError()
            return None
        mac = hmac.new(self._key, _canonical(query), hashlib.sha256).hexdigest()
        return QueryDigest(key_id=self.key_id, hmac_hex=mac, chars=len(query))

    def matches(self, query: str, key_id: str, hmac_hex: str) -> bool:
        """True if ``query`` produced ``hmac_hex`` under ``key_id`` (active or previous key)."""
        key = self._key if key_id == self.key_id else self._previous.get(key_id)
        if key is None:
            return False
        expected = hmac.new(key, _canonical(query), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, hmac_hex)
