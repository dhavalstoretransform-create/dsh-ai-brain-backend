"""Stage 3.8.6 retrieval metrics against hand-calculated values (pure)."""

import math
import uuid

import pytest

from app.modules.evaluation import metrics as m
from app.modules.evaluation.report import question_metrics

A, B, C, D, E, F = (uuid.UUID(int=i) for i in range(1, 7))
DOC1, DOC2, DOC3 = (uuid.UUID(int=100 + i) for i in range(3))
# Judgements for one question: A highly relevant, B relevant, C partial, D judged not relevant.
GRADES = {A: 3, B: 2, C: 1, D: 0}
RELEVANT = m.relevant_set(GRADES)  # {A, B, C}


def approx(value: float) -> object:
    return pytest.approx(value, abs=1e-12)


def test_relevance_follows_the_threshold() -> None:
    assert RELEVANT == {A, B, C}
    assert m.relevant_set(GRADES, 2) == {A, B}
    assert m.relevant_set(GRADES, 3) == {A}


def test_precision_recall_hit_and_rr_on_a_ranked_list() -> None:
    ranked = [D, B, E, A, C]  # relevant at ranks 2, 4 and 5
    assert m.precision_at_k(ranked, RELEVANT, 1) == 0.0
    assert m.precision_at_k(ranked, RELEVANT, 3) == approx(1 / 3)
    assert m.precision_at_k(ranked, RELEVANT, 5) == approx(3 / 5)
    assert m.recall_at_k(ranked, RELEVANT, 1) == 0.0
    assert m.recall_at_k(ranked, RELEVANT, 3) == approx(1 / 3)
    assert m.recall_at_k(ranked, RELEVANT, 5) == 1.0
    assert m.hit_at_k(ranked, RELEVANT, 1) == 0.0
    assert m.hit_at_k(ranked, RELEVANT, 2) == 1.0
    assert m.reciprocal_rank(ranked, RELEVANT) == 0.5


def test_ndcg_uses_graded_gains_and_the_ideal_order() -> None:
    ranked = [D, B, E, A, C]
    # DCG@5 = (2^2-1)/log2(3) + (2^3-1)/log2(5) + (2^1-1)/log2(6)
    dcg = 3 / math.log2(3) + 7 / math.log2(5) + 1 / math.log2(6)
    # Ideal: A, B, C -> 7/log2(2) + 3/log2(3) + 1/log2(4)
    idcg = 7 / 1 + 3 / math.log2(3) + 1 / 2
    assert m.ndcg_at_k(ranked, GRADES, 5) == approx(dcg / idcg)
    # @1: nothing relevant at rank 1.
    assert m.ndcg_at_k(ranked, GRADES, 1) == 0.0
    # The ideal ranking scores 1; a grade-1 chunk first scores less than a grade-3 chunk first.
    assert m.ndcg_at_k([A, B, C], GRADES, 3) == approx(1.0)
    assert m.ndcg_at_k([C], GRADES, 1) < m.ndcg_at_k([A], GRADES, 1) == approx(1.0)
    # IDCG@2 uses only the two best grades.
    assert m.ndcg_at_k([B, A], GRADES, 2) == approx((3 + 7 / math.log2(3)) / (7 + 3 / math.log2(3)))


def test_an_empty_result_scores_zero_everywhere() -> None:
    for k in (1, 5):
        assert m.precision_at_k([], RELEVANT, k) == 0.0
        assert m.recall_at_k([], RELEVANT, k) == 0.0
        assert m.hit_at_k([], RELEVANT, k) == 0.0
        assert m.ndcg_at_k([], GRADES, k) == 0.0
    assert m.reciprocal_rank([], RELEVANT) == 0.0


def test_fewer_results_than_k_keep_k_as_the_precision_denominator() -> None:
    assert m.precision_at_k([A, B], RELEVANT, 10) == approx(2 / 10)
    assert m.recall_at_k([A, B], RELEVANT, 10) == approx(2 / 3)
    assert m.ndcg_at_k([A, B], GRADES, 10) == approx((7 + 3 / math.log2(3)) / (7 + 3 / math.log2(3) + 1 / 2))


def test_a_repeated_chunk_never_raises_a_score() -> None:
    ranked = [A, A, A, B]
    assert m.first_occurrences(ranked) == [A, None, None, B]
    assert m.duplicate_count(ranked) == 2
    assert m.precision_at_k(ranked, RELEVANT, 3) == approx(1 / 3)  # the repeats count as misses
    assert m.recall_at_k(ranked, RELEVANT, 3) == approx(1 / 3)
    assert m.ndcg_at_k(ranked, GRADES, 3) == m.ndcg_at_k([A, E, E], GRADES, 3)
    assert m.ndcg_at_k(ranked, GRADES, 4) <= 1.0


def test_unjudged_chunks_count_as_not_relevant() -> None:
    assert m.precision_at_k([E, F], RELEVANT, 2) == 0.0
    assert m.ndcg_at_k([E, A], GRADES, 2) == approx((7 / math.log2(3)) / (7 + 3 / math.log2(3)))


def test_metrics_without_relevant_items_are_undefined_not_zero() -> None:
    with pytest.raises(ValueError, match="recall"):
        m.recall_at_k([A], set(), 1)
    with pytest.raises(ValueError, match="nDCG"):
        m.ndcg_at_k([A], {A: 0}, 1)
    with pytest.raises(ValueError, match="document recall"):
        m.document_recall_at_k([DOC1], set(), 1)


@pytest.mark.parametrize("k", [0, -1, True, 1.5])
def test_k_must_be_a_positive_integer(k: object) -> None:
    with pytest.raises(ValueError, match="k must"):
        m.precision_at_k([A], RELEVANT, k)  # type: ignore[arg-type]


def test_several_chunks_of_one_document_count_that_document_once() -> None:
    ranked = [A, B, C, E]
    documents = [DOC1, DOC1, DOC1, DOC2]  # A, B and C all come from DOC1
    relevant_documents = {DOC1, DOC3}
    out = question_metrics(ranked, documents, GRADES, relevant_documents, (1, 3, 4), 1)
    assert out["document_recall@1"] == 0.5
    assert out["document_recall@3"] == 0.5  # DOC1 three times is still one document of two
    assert out["document_hit_rate@1"] == 1.0
    assert out["document_coverage"] == 0.5
    assert out["recall@3"] == 1.0 and out["precision@4"] == approx(3 / 4)
    assert out["chunk_coverage"] == 1.0 and out["reciprocal_rank"] == 1.0
    assert set(out) == {
        "reciprocal_rank",
        "chunk_coverage",
        "document_coverage",
        *(
            f"{name}@{k}"
            for k in (1, 3, 4)
            for name in ("precision", "recall", "hit_rate", "ndcg", "document_recall", "document_hit_rate")
        ),
    }


def test_question_metrics_use_the_threshold() -> None:
    ranked = [C, A]
    loose = question_metrics(ranked, [DOC1, DOC1], GRADES, {DOC1}, (1,), 1)
    strict = question_metrics(ranked, [DOC1, DOC1], GRADES, {DOC1}, (1,), 3)
    assert loose["precision@1"] == 1.0 and loose["reciprocal_rank"] == 1.0
    assert strict["precision@1"] == 0.0 and strict["reciprocal_rank"] == 0.5


def test_distribution_and_percentile() -> None:
    assert m.distribution([]).as_dict() == {
        "n": 0,
        "mean": None,
        "median": None,
        "p95": None,
        "min": None,
        "max": None,
    }
    small = m.distribution([4.0, 1.0, 3.0, 2.0])
    assert (small.n, small.mean, small.median, small.minimum, small.maximum) == (4, 2.5, 2.5, 1.0, 4.0)
    assert small.p95 is None  # fewer than MIN_P95_SAMPLES samples: no tail claimed
    big = m.distribution([float(v) for v in range(1, 21)])
    assert big.median == 10.5 and big.p95 == 19.0  # nearest rank: ceil(0.95 * 20) = 19
    assert m.percentile([5.0], 95) == 5.0 and m.percentile([1.0, 2.0, 3.0], 0) == 1.0
    assert m.mean([]) is None and m.mean([1.0, 2.0]) == 1.5
