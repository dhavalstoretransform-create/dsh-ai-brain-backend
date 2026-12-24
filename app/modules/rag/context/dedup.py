"""Deterministic, local deduplication of retrieval results (Stage 3.8.5). No model, no I/O.

Results are compared in rank order; each one is checked only against results already kept, so the
highest-ranked representative always survives and the outcome depends only on the input order.
A result is dropped when, against some kept result:

1. **duplicate_chunk**: it is the same chunk (same id) again;
2. **duplicate_content**: its text is byte-identical;
3. **normalized_duplicate**: its words are identical after Unicode NFKC and case folding
   (punctuation and spacing ignored);
4. **near_duplicate**: its word shingles (runs of ``CONTEXT_DEDUP_SHINGLE_WORDS`` words) overlap
   the kept text by Jaccard >= ``CONTEXT_DEDUP_JACCARD`` or are contained in it by
   >= ``CONTEXT_DEDUP_CONTAINMENT`` (the share of its own shingles found there), **and** it adds no
   word the kept text does not have. The last condition keeps similar passages that differ in a
   name, number or date, which often matter most; and overlapping neighbour chunks (Stage 3.6
   overlap is at most 20%) stay far below both thresholds.

Texts shorter than one shingle are only matched by rules 1 to 3. A lower-ranked result that
contains a kept result plus new text is kept: it adds information.
"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass

from app.modules.rag.context.models import ExclusionReason

_WORD = re.compile(r"\w+")  # Unicode letters, digits and underscore


@dataclass(frozen=True, slots=True)
class TextFingerprint:
    exact: str
    normalized: str
    words: frozenset[str]
    shingles: frozenset[tuple[str, ...]]


def normalized_words(text: str) -> list[str]:
    return _WORD.findall(unicodedata.normalize("NFKC", text).casefold())


def fingerprint(text: str, shingle_words: int) -> TextFingerprint:
    words = normalized_words(text)
    if len(words) >= shingle_words:
        shingles = frozenset(
            tuple(words[i : i + shingle_words]) for i in range(len(words) - shingle_words + 1)
        )
    else:
        shingles = frozenset()
    return TextFingerprint(
        exact=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        normalized=hashlib.sha256(" ".join(words).encode("utf-8")).hexdigest(),
        words=frozenset(words),
        shingles=shingles,
    )


def duplicate_reason(
    candidate: TextFingerprint, kept: TextFingerprint, *, jaccard: float, containment: float
) -> ExclusionReason | None:
    """Why ``candidate`` (lower-ranked) duplicates ``kept``, or None."""
    if candidate.exact == kept.exact:
        return ExclusionReason.DUPLICATE_CONTENT
    if candidate.normalized == kept.normalized:
        return ExclusionReason.NORMALIZED_DUPLICATE
    if not candidate.shingles or not kept.shingles or not candidate.words <= kept.words:
        return None
    shared = len(candidate.shingles & kept.shingles)
    if not shared:
        return None
    union = len(candidate.shingles) + len(kept.shingles) - shared
    if shared / union >= jaccard or shared / len(candidate.shingles) >= containment:
        return ExclusionReason.NEAR_DUPLICATE
    return None
