"""Context assembly evaluation (Stage 3.8.6) over a Stage 3.8.5 ``AssembledContext``.

For one question, with ``relevant`` = the chunks judged relevant:

* A relevant retrieved chunk is **covered** when it is included as a segment, or when it was
  removed as a duplicate (duplicate chunk, identical or normalised text, or a near-duplicate that
  adds no new word) of a segment that is included: its text is then present in the context.
* It is **lost** when it was retrieved but is not covered (over budget, empty, tokenizer
  unavailable, or a duplicate of an excerpt that was itself left out).
* **Truncated** relevant chunks are covered but only partly present.

Coverage is decided at chunk level from the 3.8.5 decisions; it is not a judgement of meaning.
A near-duplicate's own wording is guaranteed to add no new word, but word order can differ, so
"covered" means "its words are in the context", not "its meaning was verified".

Metrics:
* **context recall (retrieved)** = covered / relevant chunks retrieved: what assembly lost.
* **context recall** = covered / all relevant chunks: retrieval and assembly together.
* **context precision** = included segments that are relevant (themselves, or carrying a
  relevant duplicate) / included segments.
* token utilisation, truncation rate, duplicate-removal rate, budget compliance, and
  provenance preservation (each segment's ids and attribution equal the retrieval result's).
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.modules.rag.context import AssembledContext, ExclusionReason
from app.modules.rag.context.models import DUPLICATE_REASONS
from app.modules.retrieval.search import RetrievedChunk


@dataclass(frozen=True, slots=True)
class ContextOutcome:
    status: str
    segments: int
    used_tokens: int
    maximum_tokens: int
    budget_compliant: bool
    token_utilization: float
    truncated_segments: int
    duplicates_removed: int
    received: int
    provenance_preserved: float | None  # share of segments; None without segments
    relevant_retrieved: int = 0
    covered: int = 0
    covered_via_duplicate: int = 0
    truncated_relevant: int = 0
    lost: dict[str, int] = field(default_factory=dict)  # reason -> count
    relevant_total: int = 0
    relevant_segments: int = 0

    @property
    def context_recall_retrieved(self) -> float | None:
        return self.covered / self.relevant_retrieved if self.relevant_retrieved else None

    @property
    def context_recall(self) -> float | None:
        return self.covered / self.relevant_total if self.relevant_total else None

    @property
    def context_precision(self) -> float | None:
        return self.relevant_segments / self.segments if self.segments else None

    @property
    def truncation_rate(self) -> float | None:
        return self.truncated_segments / self.segments if self.segments else None

    @property
    def duplicate_removal_rate(self) -> float | None:
        return self.duplicates_removed / self.received if self.received else None


def _provenance_matches(segment: object, source: RetrievedChunk) -> bool:
    p = segment.provenance  # type: ignore[attr-defined]
    return (
        segment.chunk_id == source.chunk_id  # type: ignore[attr-defined]
        and segment.document_id == source.document_id  # type: ignore[attr-defined]
        and segment.version_id == source.version_id  # type: ignore[attr-defined]
        and segment.retrieval_score == source.score  # type: ignore[attr-defined]
        and (p.title, p.source_url, p.heading_path, p.chunk_index, p.page_start, p.page_end)
        == (
            source.document_title,
            source.source_url,
            source.heading_path,
            source.chunk_index,
            source.page_start,
            source.page_end,
        )
    )


def evaluate_context(
    context: AssembledContext,
    retrieved: Sequence[RetrievedChunk],
    relevant: set[uuid.UUID] | None = None,
) -> ContextOutcome:
    """``relevant`` is None for unanswerable questions (only the structural measures apply)."""
    by_rank = {rank: item for rank, item in enumerate(retrieved, start=1)}
    included = {s.chunk_id for s in context.segments}
    preserved = [_provenance_matches(s, by_rank[s.rank]) for s in context.segments if s.rank in by_rank]
    budget = context.budget
    base = {
        "status": context.status.value,
        "segments": len(context.segments),
        "used_tokens": budget.used_tokens,
        "maximum_tokens": budget.maximum_tokens,
        "budget_compliant": budget.used_tokens <= budget.maximum_tokens,
        "token_utilization": budget.used_tokens / budget.maximum_tokens if budget.maximum_tokens else 0.0,
        "truncated_segments": context.statistics.truncated,
        "duplicates_removed": context.statistics.duplicates_removed,
        "received": context.statistics.received,
        "provenance_preserved": (sum(preserved) / len(context.segments)) if context.segments else None,
    }
    if relevant is None:
        return ContextOutcome(**base)

    retrieved_ids = {item.chunk_id for item in retrieved}
    relevant_retrieved = relevant & retrieved_ids
    truncated = {s.chunk_id for s in context.segments if s.truncated}
    # Each excluded result's fate; for repeated chunk ids the first decision is the chunk's own.
    exclusion: dict[uuid.UUID, tuple[ExclusionReason, uuid.UUID | None]] = {}
    for entry in context.excluded:
        exclusion.setdefault(entry.chunk_id, (entry.reason, entry.duplicate_of))
    covered = via_duplicate = truncated_relevant = 0
    lost: dict[str, int] = {}
    for chunk_id in sorted(relevant_retrieved):
        if chunk_id in included:
            covered += 1
            truncated_relevant += chunk_id in truncated
            continue
        reason, representative = exclusion.get(chunk_id, (None, None))
        if reason in DUPLICATE_REASONS and representative in included:
            covered += 1
            via_duplicate += 1
            truncated_relevant += representative in truncated
            continue
        key = (
            "duplicate_of_excluded"
            if reason in DUPLICATE_REASONS
            else (reason.value if reason else "missing")
        )
        lost[key] = lost.get(key, 0) + 1
    relevant_segments = sum(
        1
        for s in context.segments
        if s.chunk_id in relevant or any(d.chunk_id in relevant for d in s.duplicates)
    )
    return ContextOutcome(
        **base,
        relevant_retrieved=len(relevant_retrieved),
        covered=covered,
        covered_via_duplicate=via_duplicate,
        truncated_relevant=truncated_relevant,
        lost=lost,
        relevant_total=len(relevant),
        relevant_segments=relevant_segments,
    )
