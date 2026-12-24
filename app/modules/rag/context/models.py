"""The assembled context (Stage 3.8.5): a stable, validated structure for downstream orchestration.

Every excerpt is retrieved document text and stays **untrusted**: ``ContextSegment.trusted`` can
only be ``False``. There is no field for instructions; the application's own instructions are
never part of an assembled context.
"""

import uuid
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CONTEXT_VERSION = "1.0"


class ContextStatus(StrEnum):
    OK = "ok"  # at least one excerpt is included
    NO_RESULTS = "no_results"  # retrieval returned nothing
    NO_USABLE_CONTENT = "no_usable_content"  # every result was empty after clean-up
    BUDGET_EXHAUSTED = "budget_exhausted"  # results exist, but none fits the token budget
    TOKENIZER_UNAVAILABLE = "tokenizer_unavailable"  # nothing could be counted (no fallback)


class ExclusionReason(StrEnum):
    DUPLICATE_CHUNK = "duplicate_chunk"  # the same chunk id again
    DUPLICATE_CONTENT = "duplicate_content"  # byte-identical text
    NORMALIZED_DUPLICATE = "normalized_duplicate"  # identical words (case, spacing, punctuation aside)
    NEAR_DUPLICATE = "near_duplicate"  # overlapping text that adds no new word
    EMPTY_CONTENT = "empty_content"  # nothing left after removing control characters
    OVER_BUDGET = "over_budget"  # does not fit the remaining budget
    TOKENIZER_UNAVAILABLE = "tokenizer_unavailable"


DUPLICATE_REASONS = frozenset(
    {
        ExclusionReason.DUPLICATE_CHUNK,
        ExclusionReason.DUPLICATE_CONTENT,
        ExclusionReason.NORMALIZED_DUPLICATE,
        ExclusionReason.NEAR_DUPLICATE,
    }
)


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SegmentProvenance(_Frozen):
    """Attribution exactly as the Stage 3.8.4 retrieval result gave it (nothing added)."""

    title: str
    source_url: str | None
    heading_path: list[str]
    chunk_index: int
    page_start: int | None
    page_end: int | None


class DuplicateReference(_Frozen):
    """A lower-ranked result dropped as a duplicate of the segment that carries this reference:
    its attribution is kept, so the same text found in several places stays traceable."""

    rank: int
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    retrieval_score: float
    title: str
    source_url: str | None
    reason: ExclusionReason


class ContextSegment(_Frozen):
    position: int = Field(description="Order in the context, from 1.")
    rank: int = Field(description="Rank in the retrieval result, from 1 (unchanged).")
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    retrieval_score: float = Field(description="The retrieval score, unchanged.")
    content: str
    provenance: SegmentProvenance
    token_count: int = Field(
        description="Tokens of this excerpt's rendered block, provenance lines included."
    )
    trusted: Literal[False] = False
    truncated: bool
    omitted_chars: int = Field(description="Characters cut off the end when truncated (0 otherwise).")
    duplicates: list[DuplicateReference]


class ExcludedResult(_Frozen):
    rank: int
    chunk_id: uuid.UUID
    reason: ExclusionReason
    duplicate_of: uuid.UUID | None = None


class ContextBudget(_Frozen):
    tokenizer: str
    estimated: bool = Field(description="True when counts are a character-based estimate.")
    maximum_tokens: int
    used_tokens: int
    remaining_tokens: int


class ContextStatistics(_Frozen):
    received: int
    included: int
    duplicates_removed: int
    empty_removed: int
    over_budget: int
    truncated: int


class AssembledContext(_Frozen):
    context_version: Literal["1.0"] = CONTEXT_VERSION
    status: ContextStatus
    agent_key: str
    segments: list[ContextSegment]
    excluded: list[ExcludedResult]
    budget: ContextBudget
    statistics: ContextStatistics
    text: str = Field(
        description="The exact rendering counted against the budget (empty when nothing is included). "
        "It is untrusted data for a user/data message, never for system instructions."
    )

    @property
    def has_context(self) -> bool:
        return self.status is ContextStatus.OK
