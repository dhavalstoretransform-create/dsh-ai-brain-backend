"""Turn-level and conversation-level scoring of the multi-turn benchmark (pure; no live system)."""

import uuid

import pytest

from app.modules.evaluation import multiturn as mt
from app.modules.evaluation.multiturn_metrics import (
    Judgement,
    TurnResult,
    applies,
    cross_document,
    evaluate,
    topic_switch,
    turn_retrieval,
)
from tests.unit.test_evaluation_multiturn import C1, C2, C3, DOC_B, conversation, dataset, ev, turn

OTHER = uuid.UUID(int=99)


def loaded(conversations=None):
    return mt.parse_multiturn_draft(dataset(conversations)).dataset


def test_turn_retrieval_uses_the_graded_evidence():
    t = loaded().conversations[0].turns[0]  # C1 graded 3
    perfect = turn_retrieval(t, [uuid.UUID(C1), OTHER], k=5)
    assert perfect == {"recall": 1.0, "hit": 1.0, "mrr": 1.0, "ndcg": 1.0}
    second = turn_retrieval(t, [OTHER, uuid.UUID(C1)], k=5)
    assert second["mrr"] == 0.5 and second["recall"] == 1.0 and 0 < second["ndcg"] < 1
    assert turn_retrieval(t, [OTHER], k=5)["recall"] == 0.0


def test_retrieval_is_scored_only_on_scorable_turns_and_split_by_context():
    ds = loaded()
    results = [
        TurnResult("MT-ER-001", 1, [uuid.UUID(C1)]),
        TurnResult("MT-ER-001", 2, [OTHER]),  # the rewrite turn misses
        TurnResult("MT-ER-001", 3, [uuid.UUID(C1)]),  # reuse_context: not retrieval-scored
    ]
    report = evaluate(ds, results, k=5)
    r = report["retrieval"]
    assert r["all"]["n"] == 2 and r["all"]["recall"] == 0.5
    assert r["self_contained"]["recall"] == 1.0 and r["context_required"]["recall"] == 0.0
    assert r["by_position"]["turns_1_3"]["n"] == 2
    assert r["by_category"]["entity_resolution"]["n"] == 2
    assert r["scorable_turns_without_results"] == 0
    assert evaluate(ds, [], k=5)["retrieval"]["scorable_turns_without_results"] == 2


def test_missing_judgements_are_reported_never_counted_as_passes():
    ds = loaded()
    report = evaluate(ds, [TurnResult("MT-ER-001", 1, judgements={Judgement.BEHAVIOR_CORRECT: True})])
    behavior = report["generation"]["behavior_correct"]
    assert behavior == {"value": 1.0, "n": 1, "not_judged": 2}
    assert report["generation"]["entity_resolved"] == {"value": None, "n": 0, "not_judged": 1}
    assert report["conversation"]["completion_accuracy"] == {"value": None, "n": 0}  # turns 2-3 not judged


def test_judgement_denominators():
    c = loaded().conversations[0]
    t1, t2, t3 = c.turns
    assert not applies(Judgement.CONTEXT_RESOLVED, c, t1) and applies(Judgement.CONTEXT_RESOLVED, c, t2)
    assert applies(Judgement.ENTITY_RESOLVED, c, t2) and not applies(Judgement.ENTITY_RESOLVED, c, t3)
    assert applies(Judgement.REWRITE_CORRECT, c, t2) and not applies(Judgement.REWRITE_CORRECT, c, t3)
    assert not applies(Judgement.STATE_CONSISTENT, c, t1)


def test_conversation_level_results():
    ds = loaded()
    all_good = {j: True for j in Judgement} | {Judgement.UNSUPPORTED_CLAIM: False}
    lost = all_good | {Judgement.CONTEXT_RESOLVED: False, Judgement.BEHAVIOR_CORRECT: False}
    results = [
        TurnResult("MT-ER-001", 1, [uuid.UUID(C1)], all_good),
        TurnResult("MT-ER-001", 2, [uuid.UUID(C2)], lost),
        TurnResult("MT-ER-001", 3, None, all_good),
    ]
    conv = evaluate(ds, results)["conversation"]
    assert conv["completion_accuracy"] == {"value": 0.0, "n": 1}
    assert conv["context_retention"] == {"value": 0.5, "n": 1}
    assert conv["state_consistency"] == {"value": 1.0, "n": 1}


def test_no_combined_score():
    report = evaluate(loaded(), [])
    assert set(report) == {
        "retrieval",
        "generation",
        "conversation",
        "conversational",
        "scope",
        "recommendation",
    }
    flat = str(report)
    assert "overall" not in flat and "combined" not in flat


def test_unanswerable_correction_topic_switch_and_cross_document_turns():
    turns = [
        turn(1, "Which episode covers grief?"),
        turn(
            2,
            "How long is it?",
            behavior="decline",
            answerability="unanswerable",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="How long is the grief episode?",
            answer=None,
            evidence=[],
            unavailable_reason="durations are not listed",
        ),
        turn(3, "Different topic: who founded the coaching service?", evidence=[ev(C2), ev(C3, DOC_B)]),
    ]
    deps = [{"turn_id": 2, "depends_on": [1], "kind": "entity", "description": "the episode"}]
    c = conversation("MT-UN-001", "unanswerable_follow_up", turns=turns, deps=deps, entities=[])
    ds = loaded([c])
    t1, _t2, t3 = ds.conversations[0].turns
    assert topic_switch(t3) and not topic_switch(t1) and cross_document(t3)
    results = [
        TurnResult(
            "MT-UN-001", 2, judgements={Judgement.BEHAVIOR_CORRECT: False, Judgement.UNSUPPORTED_CLAIM: True}
        ),
        TurnResult(
            "MT-UN-001", 3, judgements={Judgement.BEHAVIOR_CORRECT: True, Judgement.ANSWER_GROUNDED: True}
        ),
    ]
    conv = evaluate(ds, results)["conversation"]
    assert conv["unanswerable_handling"] == {"value": 0.0, "n": 1}
    assert conv["unsupported_answer_rate_on_unanswerable"] == {"value": 1.0, "n": 1}
    assert conv["topic_switching"] == {"value": 1.0, "n": 1}
    assert conv["multi_document_reasoning"] == {"value": 1.0, "n": 1}


def test_long_conversation_degradation_compares_early_and_late_turns():
    turns = [turn(1, "Tell me about the grief episode.")]
    deps = []
    for n in range(2, 13):
        turns.append(
            turn(
                n,
                f"And what about part {n} of it?",
                context=True,
                retrieval="rewrite_and_retrieve",
                query=f"What does the grief episode say in part {n}?",
            )
        )
        deps.append({"turn_id": n, "depends_on": [1], "kind": "topic", "description": "the grief episode"})
    c = conversation("MT-LC-001", "long_conversation", turns=turns, deps=deps, entities=[])
    ds = loaded([c])
    results = [TurnResult("MT-LC-001", n, [uuid.UUID(C1)] if n <= 5 else [OTHER]) for n in range(1, 13)]
    d = evaluate(ds, results)["conversation"]["long_conversation_degradation"]
    assert d["retrieval_recall_early"] == 1.0 and d["retrieval_recall_late"] == 0.0
    assert d["recall_change"] == pytest.approx(-1.0)


# ------------------------------------------------------------------------------ conversational metrics
from tests.unit.test_evaluation_multiturn import (  # noqa: E402
    greeting_conversation,
    recommendation_conversation,
)


def test_unnecessary_retrieval_and_intent_accuracy_are_computed():
    from app.modules.evaluation.multiturn import UserIntent

    ds = loaded([greeting_conversation()])
    results = [
        TurnResult("MT-GR-001", 1, retrieval_called=True, predicted_intent=UserIntent.GREETING),
        TurnResult(
            "MT-GR-001",
            2,
            [uuid.UUID(C1)],
            retrieval_called=True,
            predicted_intent=UserIntent.OUT_OF_SCOPE_REQUEST,
        ),
        TurnResult("MT-GR-001", 3, retrieval_called=False, predicted_intent=UserIntent.FAREWELL),
    ]
    r = evaluate(ds, results)
    assert r["conversational"]["unnecessary_retrieval_rate"] == {"value": 0.5, "n": 2}
    assert r["conversational"]["intent_accuracy"]["value"] == pytest.approx(2 / 3)
    assert r["scope"]["in_scope_intent_recognition"] == {"value": 0.0, "n": 1}  # a false refusal by intent


def test_greeting_and_farewell_accuracy_from_judgements():
    ds = loaded([greeting_conversation()])
    results = [
        TurnResult("MT-GR-001", 1, judgements={Judgement.SOCIAL_RESPONSE_APPROPRIATE: True}),
        TurnResult("MT-GR-001", 3, judgements={Judgement.CLOSURE_CORRECT: False}),
    ]
    c = evaluate(ds, results)["conversational"]
    assert c["greeting_response_accuracy"] == {"value": 1.0, "n": 1}
    assert c["farewell_recognition_accuracy"] == {"value": 0.0, "n": 1}
    assert c["naturalness"] == {"value": None, "n": 0}


def test_unsupported_coaching_recommendation_rate_has_a_zero_target():
    ds = loaded([recommendation_conversation()])
    none_yet = evaluate(ds, [])["recommendation"]["unsupported_coaching_recommendation_rate"]
    assert none_yet == {"value": None, "n": 0, "not_judged": 3, "target": 0.0, "meets_target": None}
    good = [
        TurnResult("MT-CB-001", n, judgements={Judgement.UNSUPPORTED_RECOMMENDATION: False})
        for n in (1, 2, 3)
    ]
    rate = evaluate(ds, good)["recommendation"]["unsupported_coaching_recommendation_rate"]
    assert rate["value"] == 0.0 and rate["n"] == 3 and rate["meets_target"] is True
    bad = [*good[:2], TurnResult("MT-CB-001", 3, judgements={Judgement.UNSUPPORTED_RECOMMENDATION: True})]
    rate = evaluate(ds, bad)["recommendation"]["unsupported_coaching_recommendation_rate"]
    assert rate["meets_target"] is False and rate["value"] == pytest.approx(1 / 3)


def test_the_zero_target_is_not_met_while_eligible_turns_are_unjudged():
    ds = loaded([recommendation_conversation()])
    one = [TurnResult("MT-CB-001", 1, judgements={Judgement.UNSUPPORTED_RECOMMENDATION: False})]
    rate = evaluate(ds, one)["recommendation"]["unsupported_coaching_recommendation_rate"]
    assert (rate["value"], rate["n"], rate["not_judged"]) == (0.0, 1, 2)
    assert rate["meets_target"] is None  # two turns could still hide an unsupported recommendation
    failed = [TurnResult("MT-CB-001", 1, judgements={Judgement.UNSUPPORTED_RECOMMENDATION: True})]
    rate = evaluate(ds, failed)["recommendation"]["unsupported_coaching_recommendation_rate"]
    assert rate["meets_target"] is False  # one failure is enough, judged or not


def test_recommendation_and_scope_judgement_denominators():
    ds = loaded([recommendation_conversation()])
    c = ds.conversations[0]
    t1, t2, t3 = c.turns
    assert applies(Judgement.PROBLEM_IDENTIFIED, c, t1) and applies(Judgement.PROBLEM_IDENTIFIED, c, t2)
    assert not applies(Judgement.PROBLEM_IDENTIFIED, c, t3)
    assert applies(Judgement.SERVICE_MATCH_CORRECT, c, t2) and applies(
        Judgement.CLARIFICATION_APPROPRIATE, c, t1
    )
    assert applies(Judgement.FALSE_REFUSAL, c, t2) and not applies(Judgement.REDIRECT_CORRECT, c, t2)
    results = [
        TurnResult(
            "MT-CB-001",
            2,
            judgements={Judgement.SERVICE_MATCH_CORRECT: True, Judgement.RECOMMENDATION_SUPPORTED: True},
        )
    ]
    r = evaluate(ds, results)["recommendation"]
    assert r["service_matching_accuracy"] == {"value": 1.0, "n": 1}
    assert r["evidence_supported_recommendation_rate"] == {"value": 1.0, "n": 1}
