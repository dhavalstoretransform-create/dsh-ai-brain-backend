"""Deterministic retrieval metrics (Stage 3.8.6). Pure functions over ranked chunk ids and graded labels.

Definitions (``METRICS_VERSION`` changes whenever one of them changes):

* ``ranked``: the chunk ids in the order retrieval returned them (best first).
* ``grades``: the question's graded judgements, chunk id -> 0..3. Chunks without a judgement count
  as grade 0 (not relevant).
* **Relevant**: grade >= ``threshold`` (default 1, so partially relevant counts as relevant).
* **Duplicates**: only the first occurrence of a chunk id counts; a repeat counts as not relevant
  (gain 0), so returning the same chunk twice can never raise a score.
* **Precision@K** = relevant first occurrences among the top K / K. The denominator is always K:
  returning fewer than K results lowers precision (an empty result gives 0).
* **Recall@K** = distinct relevant chunks in the top K / all relevant chunks of the question.
* **Hit rate@K** = 1 if any relevant chunk is in the top K, else 0.
* **Reciprocal rank** = 1 / rank of the first relevant chunk in the whole returned list, else 0;
  **MRR** is its mean.
* **nDCG@K**: DCG = sum over the top K of (2^grade - 1) / log2(rank + 1); IDCG is the DCG of the
  question's judged grades sorted best first (top K); nDCG = DCG / IDCG. Graded: a grade-3 chunk at
  rank 1 is worth more than a grade-1 chunk.
* **Document metrics** count each relevant document once, however many of its chunks are returned
  or judged: a document is relevant if one of its chunks (or a document label) has grade >=
  ``threshold``.

These metrics are defined only for **answerable** questions with at least one relevant chunk. The
caller never feeds unanswerable questions into them (see ``evaluation.runner``): those are reported
separately (empty-result rate, result counts, top scores).
"""

import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

METRICS_VERSION = "1"


def first_occurrences(ranked: Sequence[uuid.UUID]) -> list[uuid.UUID | None]:
    """``ranked`` with every repeat replaced by None (keeps positions)."""
    seen: set[uuid.UUID] = set()
    out: list[uuid.UUID | None] = []
    for chunk_id in ranked:
        out.append(None if chunk_id in seen else chunk_id)
        seen.add(chunk_id)
    return out


def duplicate_count(ranked: Sequence[uuid.UUID]) -> int:
    return len(ranked) - len(set(ranked))


def relevant_set(grades: Mapping[uuid.UUID, int], threshold: int = 1) -> set[uuid.UUID]:
    return {chunk_id for chunk_id, grade in grades.items() if grade >= threshold}


def _check_k(k: int) -> None:
    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("k must be a positive integer")


def precision_at_k(ranked: Sequence[uuid.UUID], relevant: set[uuid.UUID], k: int) -> float:
    _check_k(k)
    hits = sum(
        1 for chunk_id in first_occurrences(ranked)[:k] if chunk_id is not None and chunk_id in relevant
    )
    return hits / k


def recall_at_k(ranked: Sequence[uuid.UUID], relevant: set[uuid.UUID], k: int) -> float:
    _check_k(k)
    if not relevant:
        raise ValueError("recall is undefined without relevant items")
    return len(relevant & set(ranked[:k])) / len(relevant)


def hit_at_k(ranked: Sequence[uuid.UUID], relevant: set[uuid.UUID], k: int) -> float:
    _check_k(k)
    return 1.0 if relevant & set(ranked[:k]) else 0.0


def reciprocal_rank(ranked: Sequence[uuid.UUID], relevant: set[uuid.UUID]) -> float:
    for position, chunk_id in enumerate(ranked, start=1):
        if chunk_id in relevant:
            return 1.0 / position
    return 0.0


def _gain(grade: int) -> float:
    return float(2**grade - 1)


def ndcg_at_k(ranked: Sequence[uuid.UUID], grades: Mapping[uuid.UUID, int], k: int) -> float:
    _check_k(k)
    ideal_grades = sorted((g for g in grades.values() if g > 0), reverse=True)[:k]
    idcg = sum(_gain(g) / math.log2(i + 2) for i, g in enumerate(ideal_grades))
    if idcg == 0:
        raise ValueError("nDCG is undefined without a positive grade")
    dcg = sum(
        _gain(grades.get(chunk_id, 0)) / math.log2(i + 2)
        for i, chunk_id in enumerate(first_occurrences(ranked)[:k])
        if chunk_id is not None
    )
    return dcg / idcg


def document_recall_at_k(
    ranked_documents: Sequence[uuid.UUID], relevant_documents: set[uuid.UUID], k: int
) -> float:
    _check_k(k)
    if not relevant_documents:
        raise ValueError("document recall is undefined without relevant documents")
    return len(relevant_documents & set(ranked_documents[:k])) / len(relevant_documents)


# --- Aggregation -----------------------------------------------------------------------------------

MIN_P95_SAMPLES = 20


@dataclass(frozen=True, slots=True)
class Distribution:
    n: int
    mean: float | None
    median: float | None
    p95: float | None  # None below MIN_P95_SAMPLES samples (too few for a meaningful tail)
    minimum: float | None
    maximum: float | None

    def as_dict(self) -> dict[str, float | int | None]:
        return {
            "n": self.n,
            "mean": self.mean,
            "median": self.median,
            "p95": self.p95,
            "min": self.minimum,
            "max": self.maximum,
        }


def percentile(values: Sequence[float], p: float) -> float:
    """Nearest-rank percentile (p in 0..100) of a non-empty sequence."""
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def distribution(values: Sequence[float]) -> Distribution:
    if not values:
        return Distribution(0, None, None, None, None, None)
    ordered = sorted(values)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    return Distribution(
        n=len(ordered),
        mean=sum(ordered) / len(ordered),
        median=median,
        p95=percentile(ordered, 95) if len(ordered) >= MIN_P95_SAMPLES else None,
        minimum=ordered[0],
        maximum=ordered[-1],
    )


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None
