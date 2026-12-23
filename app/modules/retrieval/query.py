"""Query normalisation (Stage 3.8.3): the one place a retrieval query is turned into the exact text
that is embedded and hashed for the audit log.

It applies the same character-level clean-up as document text (``extraction.normalize.clean_text``,
normaliser 1.1): Unicode NFC, invisible characters removed, Latin ligatures expanded, control
characters removed. A query is a single line, so every run of whitespace (newlines included)
becomes one space and the ends are trimmed. Nothing is lower-cased or folded: BGE-M3 is
case-sensitive and documents keep their case too.

The function is idempotent, so the API (before sending) and the query embedding service (on
receipt) can both apply it and agree on the text. The platform is English-only; queries are not
translated or language-detected.
"""

import re

from app.modules.extraction.normalize import clean_text

QUERY_NORMALIZER_VERSION = "1"
_WHITESPACE = re.compile(r"\s+")


def normalize_query(query: str) -> str:
    """The normalised query text (may be empty: callers reject an empty result)."""
    return _WHITESPACE.sub(" ", clean_text(query)).strip()
