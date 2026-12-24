"""Stage 3.8.6 context evaluation over real Stage 3.8.5 assemblies (pure: no database or Qdrant)."""

import uuid
from dataclasses import replace

import pytest

from app.core.config import Settings
from app.modules.evaluation.context_eval import evaluate_context
from app.modules.rag.context import ContextStatus, assemble_context
from tests.unit.test_context_assembly import BOOKING, GOALS, INVOICES, chunk, result


@pytest.fixture
def cfg(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "CONTEXT_MAX_TOKENS": 4000,
            "CONTEXT_WINDOW_TOKENS": None,
            "CONTEXT_TOKENIZER": "tiktoken/cl100k_base",
            "CONTEXT_TOKENIZER_FALLBACK": True,
            "CONTEXT_TRUNCATION": True,
            "CONTEXT_MIN_TRUNCATED_TOKENS": 64,
        }
    )


def test_relevant_chunks_kept_in_the_context_are_covered(cfg: Settings) -> None:
    items = [chunk(BOOKING, 0.9), chunk(INVOICES, 0.8), chunk(GOALS, 0.7)]
    context = assemble_context(result(*items), cfg)
    outcome = evaluate_context(context, items, {items[0].chunk_id, items[2].chunk_id})
    assert (outcome.relevant_retrieved, outcome.covered, outcome.lost) == (2, 2, {})
    assert outcome.context_recall_retrieved == 1.0 and outcome.context_recall == 1.0
    assert outcome.context_precision == pytest.approx(2 / 3)
    assert outcome.provenance_preserved == 1.0 and outcome.budget_compliant
    assert outcome.token_utilization == pytest.approx(context.budget.used_tokens / 4000)
    assert outcome.truncation_rate == 0.0 and outcome.duplicate_removal_rate == 0.0


def test_relevant_chunks_retrieval_missed_lower_only_end_to_end_recall(cfg: Settings) -> None:
    items = [chunk(BOOKING, 0.9)]
    outcome = evaluate_context(
        assemble_context(result(*items), cfg), items, {items[0].chunk_id, uuid.uuid4()}
    )
    assert outcome.relevant_total == 2 and outcome.relevant_retrieved == 1
    assert outcome.context_recall_retrieved == 1.0 and outcome.context_recall == 0.5


def test_a_relevant_duplicate_of_a_kept_excerpt_is_covered_through_it(cfg: Settings) -> None:
    kept, copy = chunk(BOOKING, 0.9), chunk(BOOKING, 0.8)  # identical text, another chunk
    again = replace(kept)  # the same chunk id returned twice
    items = [kept, again, copy, chunk(GOALS, 0.6)]
    context = assemble_context(result(*items), cfg)
    assert {e.reason.value for e in context.excluded} >= {"duplicate_content"}
    outcome = evaluate_context(context, items, {copy.chunk_id})
    assert (outcome.covered, outcome.covered_via_duplicate, outcome.lost) == (1, 1, {})
    assert outcome.context_precision == 0.5  # the kept excerpt carries the relevant duplicate
    assert outcome.duplicates_removed == 2 and outcome.duplicate_removal_rate == 0.5


def test_a_relevant_chunk_over_budget_is_lost_with_its_reason(cfg: Settings) -> None:
    huge = chunk(f"{INVOICES} " * 40, 0.8)
    items = [chunk(BOOKING, 0.9), huge]
    tight = cfg.model_copy(update={"CONTEXT_TRUNCATION": False})
    context = assemble_context(result(*items), tight, max_tokens=400)
    outcome = evaluate_context(context, items, {huge.chunk_id})
    assert outcome.lost == {"over_budget": 1} and outcome.covered == 0
    assert outcome.context_recall_retrieved == 0.0 and outcome.context_precision == 0.0
    assert outcome.budget_compliant and outcome.used_tokens <= 400


def test_a_duplicate_of_an_excerpt_that_was_left_out_is_lost(cfg: Settings) -> None:
    text = f"{INVOICES} " * 40
    first, copy = chunk(text, 0.9), chunk(text, 0.8)
    tight = cfg.model_copy(update={"CONTEXT_TRUNCATION": False})
    context = assemble_context(result(first, copy, chunk(GOALS, 0.5)), tight, max_tokens=300)
    outcome = evaluate_context(context, [first, copy], {copy.chunk_id})
    assert outcome.lost == {"duplicate_of_excluded": 1}


def test_a_truncated_relevant_excerpt_is_covered_and_counted_as_truncated(cfg: Settings) -> None:
    long = " ".join(
        f"Rule {i} says that bookings follow the published coaching calendar." for i in range(200)
    )
    item = chunk(long, 0.9)
    context = assemble_context(result(item), cfg, max_tokens=500)
    outcome = evaluate_context(context, [item], {item.chunk_id})
    assert outcome.covered == 1 and outcome.truncated_relevant == 1
    assert outcome.truncated_segments == 1 and outcome.truncation_rate == 1.0


def test_empty_relevant_content_is_lost_as_empty(cfg: Settings) -> None:
    items = [chunk(" \n\t ", 0.9), chunk(GOALS, 0.7)]
    outcome = evaluate_context(assemble_context(result(*items), cfg), items, {items[0].chunk_id})
    assert outcome.lost == {"empty_content": 1}


def test_an_empty_result_has_no_segment_measures(cfg: Settings) -> None:
    context = assemble_context(result(), cfg)
    outcome = evaluate_context(context, [], {uuid.uuid4()})
    assert outcome.status == ContextStatus.NO_RESULTS.value and outcome.segments == 0
    assert outcome.context_precision is None and outcome.provenance_preserved is None
    assert outcome.truncation_rate is None and outcome.duplicate_removal_rate is None
    assert outcome.context_recall_retrieved is None and outcome.context_recall == 0.0


def test_unanswerable_questions_get_only_structural_measures(cfg: Settings) -> None:
    items = [chunk(BOOKING, 0.9)]
    outcome = evaluate_context(assemble_context(result(*items), cfg), items, None)
    assert outcome.relevant_total == 0 and outcome.context_recall is None and outcome.lost == {}
    assert outcome.segments == 1 and outcome.provenance_preserved == 1.0


def test_changed_attribution_is_reported_as_lost_provenance(cfg: Settings) -> None:
    items = [chunk(BOOKING, 0.9), chunk(GOALS, 0.7)]
    context = assemble_context(result(*items), cfg)
    tampered = [items[0], replace(items[1], document_title="Another title")]
    assert evaluate_context(context, tampered).provenance_preserved == 0.5
    rescored = [replace(items[0], score=0.1), items[1]]
    assert evaluate_context(context, rescored).provenance_preserved == 0.5
