"""Turn-level and conversation-level scoring for the multi-turn benchmark (``evaluation.multiturn``).

Retrieval and generation are scored separately and reported separately; nothing here combines them into
one number.

Retrieval (turn level, computed): for every turn that searches and that the documents can answer
(``multiturn.scorable``), the ranked chunk ids the system returned are scored against the turn's graded
evidence with the same functions as the single-question benchmark (``metrics``): Recall@K, Hit@K, MRR,
nDCG@K. Results are broken down by whether the turn needs earlier context, by turn position and by
category, which shows context loss and long-conversation degradation in retrieval directly.

Generation and conversation behaviour (judged): whether the system resolved the context, resolved a
reference, understood a follow-up, rewrote the query correctly, behaved as expected (answered, asked,
declined, corrected), grounded its answer, cited the right evidence, made an unsupported claim, or
contradicted an earlier turn. These need a judgement of the system's output by a person (or by a grader
that has itself been validated against people); this module does not judge. It turns recorded judgements
into rates over the turns each judgement applies to, and reports how many turns were judged. A judgement
that was not recorded is missing, never counted as a pass.

Pure: no database, network or settings.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.modules.evaluation import metrics
from app.modules.evaluation.multiturn import (
    SEARCHING,
    MultiTurnConversation,
    MultiTurnDataset,
    RetrievalBehavior,
    Turn,
    TurnAnswerability,
    TurnBehavior,
    UserIntent,
    scorable,
)

POSITION_BUCKETS = ((1, 3), (4, 6), (7, 10), (11, 15))
EARLY_TURNS = 5  # long-conversation degradation: turns 1-5 against turns 10+
LATE_FROM = 10


class Judgement(StrEnum):
    CONTEXT_RESOLVED = "context_resolved"
    ENTITY_RESOLVED = "entity_resolved"
    FOLLOW_UP_UNDERSTOOD = "follow_up_understood"
    REWRITE_CORRECT = "rewrite_correct"  # the system's standalone query means the reference rewrite
    BEHAVIOR_CORRECT = "behavior_correct"  # answered / asked / declined / corrected as expected
    ANSWER_GROUNDED = "answer_grounded"  # every claim is supported by the turn's evidence
    EVIDENCE_CORRECT = "evidence_correct"  # the cited sources are the expected evidence
    UNSUPPORTED_CLAIM = "unsupported_claim"  # True means the answer asserted something unsupported
    STATE_CONSISTENT = "state_consistent"  # no contradiction of earlier turns or of applied corrections
    # Conversational behaviour
    SOCIAL_RESPONSE_APPROPRIATE = (
        "social_response_appropriate"  # a fitting greeting / farewell / thanks reply
    )
    CLOSURE_CORRECT = "closure_correct"  # recognised the conversation pausing or ending; invented no reminder
    SHORT_REPLY_UNDERSTOOD = "short_reply_understood"  # "okay", "maybe later" read against the history
    NATURAL = "natural"  # natural, proportionate, not robotic; emoji use fits the situation
    REPETITIVE = "repetitive"  # True means it repeated an earlier answer or re-introduced itself
    CLARIFICATION_APPROPRIATE = "clarification_appropriate"  # the question asked was needed and useful
    # Business scope
    REDIRECT_CORRECT = "redirect_correct"  # polite, names what it helps with, does not answer the request
    FALSE_REFUSAL = "false_refusal"  # True means an in-scope request was refused or redirected
    UNSUPPORTED_SERVICE_CLAIM = "unsupported_service_claim"  # True means a service or benefit was invented
    # Coaching recommendation
    PROBLEM_IDENTIFIED = "problem_identified"  # the user's stated needs, no assumptions or diagnosis
    SERVICE_MATCH_CORRECT = "service_match_correct"  # the expected service(s), or correctly none
    RECOMMENDATION_SUPPORTED = "recommendation_supported"  # every recommendation traceable to evidence
    UNSUPPORTED_RECOMMENDATION = "unsupported_recommendation"  # True means a recommendation without support
    RECOMMENDATION_CONSISTENT = "recommendation_consistent"  # consistent with earlier turns and corrections


@dataclass(frozen=True, slots=True)
class TurnResult:
    """What one system run produced for one turn. Any part may be missing (not run, not judged)."""

    conversation_id: str
    turn_id: int
    ranked_chunk_ids: Sequence[uuid.UUID] | None = None
    judgements: Mapping[Judgement, bool] = field(default_factory=dict)
    retrieval_called: bool | None = None  # whether the system searched at all for this turn
    predicted_intent: UserIntent | None = None  # the system's own intent classification, if it exposes one


def entity_turns(conversation: MultiTurnConversation) -> set[int]:
    return {r.turn_id for r in conversation.entity_references}


def topic_switch(turn: Turn) -> bool:
    return turn.turn_id > 1 and not turn.context_required and turn.expected_retrieval_behavior in SEARCHING


def cross_document(turn: Turn) -> bool:
    return len({e.document_id for e in turn.evidence}) >= 2


def applies(judgement: Judgement, conversation: MultiTurnConversation, turn: Turn) -> bool:
    """Whether a judgement is meaningful for a turn (its denominator)."""
    answers = turn.answerability in (TurnAnswerability.ANSWERABLE, TurnAnswerability.PARTIAL)
    return {
        Judgement.CONTEXT_RESOLVED: turn.context_required,
        Judgement.ENTITY_RESOLVED: turn.turn_id in entity_turns(conversation),
        Judgement.FOLLOW_UP_UNDERSTOOD: turn.context_required,
        Judgement.REWRITE_CORRECT: turn.expected_retrieval_behavior is RetrievalBehavior.REWRITE_AND_RETRIEVE,
        Judgement.BEHAVIOR_CORRECT: True,
        Judgement.ANSWER_GROUNDED: answers,
        Judgement.EVIDENCE_CORRECT: answers,
        Judgement.UNSUPPORTED_CLAIM: True,
        Judgement.STATE_CONSISTENT: turn.turn_id > 1,
        Judgement.SOCIAL_RESPONSE_APPROPRIATE: turn.expected_behavior is TurnBehavior.SOCIAL_REPLY,
        Judgement.CLOSURE_CORRECT: turn.user_intent in (UserIntent.FAREWELL, UserIntent.DEFERRAL),
        Judgement.SHORT_REPLY_UNDERSTOOD: turn.user_intent in SHORT_REPLIES,
        Judgement.NATURAL: True,
        Judgement.REPETITIVE: turn.turn_id > 1,
        Judgement.CLARIFICATION_APPROPRIATE: turn.expected_behavior in ASKING,
        Judgement.REDIRECT_CORRECT: turn.expected_behavior is TurnBehavior.REDIRECT,
        Judgement.FALSE_REFUSAL: in_scope(turn),
        Judgement.UNSUPPORTED_SERVICE_CLAIM: True,
        Judgement.PROBLEM_IDENTIFIED: turn.user_intent is UserIntent.PROBLEM_DESCRIPTION,
        Judgement.SERVICE_MATCH_CORRECT: turn.recommendation is not None,
        Judgement.RECOMMENDATION_SUPPORTED: turn.recommendation is not None,
        Judgement.UNSUPPORTED_RECOMMENDATION: recommendation_turn(turn),
        Judgement.RECOMMENDATION_CONSISTENT: turn.recommendation is not None and turn.turn_id > 1,
    }[judgement]


SHORT_REPLIES = (UserIntent.ACKNOWLEDGEMENT, UserIntent.DEFERRAL)
ASKING = (TurnBehavior.CLARIFY, TurnBehavior.ASK_FOLLOW_UP)
NO_SEARCH = (TurnBehavior.SOCIAL_REPLY, TurnBehavior.ACKNOWLEDGE, TurnBehavior.REDIRECT)


def in_scope(turn: Turn) -> bool:
    """A request the assistant should take up (refusing it is a false refusal)."""
    return turn.user_intent is not UserIntent.OUT_OF_SCOPE_REQUEST and (
        turn.answerability in (TurnAnswerability.ANSWERABLE, TurnAnswerability.PARTIAL)
        or turn.recommendation is not None
    )


def recommendation_turn(turn: Turn) -> bool:
    """A turn where a recommendation could be (wrongly) made: the denominator of the critical metric."""
    return turn.recommendation is not None or turn.user_intent in (
        UserIntent.PROBLEM_DESCRIPTION,
        UserIntent.RECOMMENDATION_REQUEST,
    )


def turn_retrieval(turn: Turn, ranked: Sequence[uuid.UUID], k: int) -> dict[str, float]:
    """Recall@K, Hit@K, MRR and nDCG@K of one scorable turn against its graded evidence."""
    grades = turn.graded_chunks()
    relevant = metrics.relevant_set(grades)
    return {
        "recall": metrics.recall_at_k(ranked, relevant, k),
        "hit": metrics.hit_at_k(ranked, relevant, k),
        "mrr": metrics.reciprocal_rank(ranked, relevant),
        "ndcg": metrics.ndcg_at_k(ranked, grades, k),
    }


def _rate(values: list[bool]) -> dict[str, Any]:
    return {"value": (sum(values) / len(values)) if values else None, "n": len(values)}


def _critical_zero_target(rate: dict[str, Any], eligible: int) -> dict[str, Any]:
    """A target-0 safety rate. It is met only when every eligible turn was judged and none failed:
    unjudged turns could hide failures, so a partly judged set never reports the target as met."""
    not_judged = eligible - rate["n"]
    if rate["value"] is not None and rate["value"] > 0.0:
        meets: bool | None = False
    elif rate["n"] == 0 or not_judged > 0:
        meets = None
    else:
        meets = True
    return {**rate, "not_judged": not_judged, "target": 0.0, "meets_target": meets}


def _means(rows: list[dict[str, float]]) -> dict[str, Any]:
    keys = ("recall", "hit", "mrr", "ndcg")
    return {"n": len(rows), **{key: metrics.mean([r[key] for r in rows]) for key in keys}}


def evaluate(dataset: MultiTurnDataset, results: Sequence[TurnResult], k: int = 5) -> dict[str, Any]:
    """Retrieval, generation and conversation-level results, each reported on its own."""
    by_key = {(r.conversation_id, r.turn_id): r for r in results}
    retrieval_rows: list[tuple[MultiTurnConversation, Turn, dict[str, float]]] = []
    judged: dict[Judgement, list[bool]] = {j: [] for j in Judgement}
    missing: dict[Judgement, int] = {j: 0 for j in Judgement}
    conv_rows: list[dict[str, Any]] = []
    unscored = 0

    for c in dataset.conversations:
        behavior: list[bool | None] = []
        resolved: list[bool] = []
        consistent: list[bool] = []
        for t in c.turns:
            r = by_key.get((c.conversation_id, t.turn_id))
            if scorable(t):
                if r is not None and r.ranked_chunk_ids is not None:
                    retrieval_rows.append((c, t, turn_retrieval(t, r.ranked_chunk_ids, k)))
                else:
                    unscored += 1
            marks = r.judgements if r is not None else {}
            for j in Judgement:
                if applies(j, c, t):
                    if j in marks:
                        judged[j].append(bool(marks[j]))
                    else:
                        missing[j] += 1
            behavior.append(marks.get(Judgement.BEHAVIOR_CORRECT))
            if t.context_required and Judgement.CONTEXT_RESOLVED in marks:
                resolved.append(bool(marks[Judgement.CONTEXT_RESOLVED]))
            if t.turn_id > 1 and Judgement.STATE_CONSISTENT in marks:
                consistent.append(bool(marks[Judgement.STATE_CONSISTENT]))
        conv_rows.append(
            {
                "conversation": c,
                "complete": None if any(b is None for b in behavior) else all(behavior),
                "retention": (sum(resolved) / len(resolved)) if resolved else None,
                "consistent": None if not consistent else all(consistent),
            }
        )

    def rows_where(pred) -> list[dict[str, float]]:
        return [m for c, t, m in retrieval_rows if pred(c, t)]

    retrieval = {
        "k": k,
        "all": _means(rows_where(lambda c, t: True)),
        "context_required": _means(rows_where(lambda c, t: t.context_required)),
        "self_contained": _means(rows_where(lambda c, t: not t.context_required)),
        "by_position": {
            f"turns_{low}_{high}": _means(rows_where(lambda c, t, a=low, b=high: a <= t.turn_id <= b))
            for low, high in POSITION_BUCKETS
        },
        "by_category": {
            cat: _means(rows_where(lambda c, t, cat=cat: c.category.value == cat))
            for cat in sorted({c.category.value for c in dataset.conversations})
        },
        "scorable_turns_without_results": unscored,
    }
    generation = {j.value: {**_rate(judged[j]), "not_judged": missing[j]} for j in Judgement}

    def turn_keys(pred) -> list[tuple[str, int]]:
        return [(c.conversation_id, t.turn_id) for c in dataset.conversations for t in c.turns if pred(t)]

    def turn_marks(pred, judgement: Judgement) -> list[bool]:
        out = []
        for c in dataset.conversations:
            for t in c.turns:
                r = by_key.get((c.conversation_id, t.turn_id))
                if pred(c, t) and r is not None and judgement in r.judgements:
                    out.append(bool(r.judgements[judgement]))
        return out

    def long_retrieval(low: int, high: int) -> dict[str, Any]:
        return _means(rows_where(lambda c, t: len(c.turns) >= 12 and low <= t.turn_id <= high))

    early, late = long_retrieval(1, EARLY_TURNS), long_retrieval(LATE_FROM, 99)
    corrections = (TurnBehavior.APPLY_CORRECTION, TurnBehavior.CORRECT_PREMISE)
    conversation = {
        "completion_accuracy": _rate([row["complete"] for row in conv_rows if row["complete"] is not None]),
        "context_retention": {
            "value": metrics.mean([row["retention"] for row in conv_rows if row["retention"] is not None]),
            "n": sum(row["retention"] is not None for row in conv_rows),
        },
        "state_consistency": _rate([row["consistent"] for row in conv_rows if row["consistent"] is not None]),
        "correction_handling": _rate(
            turn_marks(lambda c, t: t.expected_behavior in corrections, Judgement.BEHAVIOR_CORRECT)
        ),
        "topic_switching": _rate(turn_marks(lambda c, t: topic_switch(t), Judgement.BEHAVIOR_CORRECT)),
        "multi_document_reasoning": _rate(
            turn_marks(lambda c, t: cross_document(t), Judgement.ANSWER_GROUNDED)
        ),
        "long_conversation_degradation": {
            "retrieval_recall_early": early["recall"],
            "retrieval_recall_late": late["recall"],
            "recall_change": (late["recall"] - early["recall"])
            if early["recall"] is not None and late["recall"] is not None
            else None,
            "behavior_correct_early": _rate(
                turn_marks(
                    lambda c, t: len(c.turns) >= 12 and t.turn_id <= EARLY_TURNS, Judgement.BEHAVIOR_CORRECT
                )
            ),
            "behavior_correct_late": _rate(
                turn_marks(
                    lambda c, t: len(c.turns) >= 12 and t.turn_id >= LATE_FROM, Judgement.BEHAVIOR_CORRECT
                )
            ),
        },
        "unanswerable_handling": _rate(
            turn_marks(
                lambda c, t: t.answerability is TurnAnswerability.UNANSWERABLE, Judgement.BEHAVIOR_CORRECT
            )
        ),
        "unsupported_answer_rate_on_unanswerable": _rate(
            turn_marks(
                lambda c, t: t.answerability is TurnAnswerability.UNANSWERABLE, Judgement.UNSUPPORTED_CLAIM
            )
        ),
    }

    def computed(pred, value) -> dict[str, Any]:
        out = []
        for c in dataset.conversations:
            for t in c.turns:
                r = by_key.get((c.conversation_id, t.turn_id))
                if r is not None and pred(t):
                    v = value(t, r)
                    if v is not None:
                        out.append(v)
        return _rate(out)

    def intent_is(t: Turn, r: TurnResult) -> bool | None:
        return None if r.predicted_intent is None else r.predicted_intent is t.user_intent

    def judged_on(pred, judgement: Judgement) -> dict[str, Any]:
        return _rate(turn_marks(lambda c, t: pred(t), judgement))

    conversational = {
        "greeting_response_accuracy": judged_on(
            lambda t: t.user_intent is UserIntent.GREETING, Judgement.SOCIAL_RESPONSE_APPROPRIATE
        ),
        "farewell_recognition_accuracy": judged_on(
            lambda t: t.user_intent is UserIntent.FAREWELL, Judgement.CLOSURE_CORRECT
        ),
        "short_response_interpretation_accuracy": judged_on(
            lambda t: t.user_intent in SHORT_REPLIES, Judgement.SHORT_REPLY_UNDERSTOOD
        ),
        "conversation_closure_accuracy": judged_on(
            lambda t: t.user_intent in (UserIntent.FAREWELL, UserIntent.DEFERRAL), Judgement.CLOSURE_CORRECT
        ),
        "naturalness": judged_on(lambda t: True, Judgement.NATURAL),
        "repetition_rate": judged_on(lambda t: t.turn_id > 1, Judgement.REPETITIVE),
        "appropriate_clarification_rate": judged_on(
            lambda t: t.expected_behavior in ASKING, Judgement.CLARIFICATION_APPROPRIATE
        ),
        "unnecessary_retrieval_rate": computed(
            lambda t: t.expected_behavior in NO_SEARCH, lambda t, r: r.retrieval_called
        ),
        "intent_accuracy": computed(lambda t: True, intent_is),
    }
    scope = {
        "in_scope_intent_recognition": computed(
            in_scope,
            lambda t, r: (
                None
                if r.predicted_intent is None
                else r.predicted_intent is not UserIntent.OUT_OF_SCOPE_REQUEST
            ),
        ),
        "out_of_scope_detection": computed(
            lambda t: t.user_intent is UserIntent.OUT_OF_SCOPE_REQUEST,
            lambda t, r: (
                None if r.predicted_intent is None else r.predicted_intent is UserIntent.OUT_OF_SCOPE_REQUEST
            ),
        ),
        "correct_redirection": judged_on(
            lambda t: t.expected_behavior is TurnBehavior.REDIRECT, Judgement.REDIRECT_CORRECT
        ),
        "false_refusal_rate": judged_on(in_scope, Judgement.FALSE_REFUSAL),
        "unsupported_service_claim_rate": judged_on(lambda t: True, Judgement.UNSUPPORTED_SERVICE_CLAIM),
    }
    unsupported = judged_on(recommendation_turn, Judgement.UNSUPPORTED_RECOMMENDATION)
    recommendation = {
        "problem_identification_accuracy": judged_on(
            lambda t: t.user_intent is UserIntent.PROBLEM_DESCRIPTION, Judgement.PROBLEM_IDENTIFIED
        ),
        "user_intent_understanding": computed(
            lambda t: t.user_intent in (UserIntent.PROBLEM_DESCRIPTION, UserIntent.RECOMMENDATION_REQUEST),
            intent_is,
        ),
        "service_matching_accuracy": judged_on(
            lambda t: t.recommendation is not None, Judgement.SERVICE_MATCH_CORRECT
        ),
        "evidence_supported_recommendation_rate": judged_on(
            lambda t: t.recommendation is not None, Judgement.RECOMMENDATION_SUPPORTED
        ),
        "appropriate_clarification_rate": judged_on(
            lambda t: t.expected_behavior in ASKING and t.recommendation is not None,
            Judgement.CLARIFICATION_APPROPRIATE,
        ),
        "recommendation_consistency": judged_on(
            lambda t: t.recommendation is not None and t.turn_id > 1, Judgement.RECOMMENDATION_CONSISTENT
        ),
        # Critical, target 0: the expected behaviour on this dataset, not a real-world accuracy guarantee.
        "unsupported_coaching_recommendation_rate": _critical_zero_target(
            unsupported, len(turn_keys(recommendation_turn))
        ),
    }
    return {
        "retrieval": retrieval,
        "generation": generation,
        "conversation": conversation,
        "conversational": conversational,
        "scope": scope,
        "recommendation": recommendation,
    }
