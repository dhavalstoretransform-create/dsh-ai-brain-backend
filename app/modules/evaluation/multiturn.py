"""Multi-turn conversational benchmark datasets (Stage 3.8.6, ``dsh-multiturn-evaluation``).

A separate dataset family from the single-question retrieval benchmark (``evaluation.dataset``): its
own schema, versions, review decisions and checksums. It reuses that benchmark's building blocks (the
``Issue`` and ``DatasetError`` types, the canonical checksum, the English-text rule, review and
validation statuses, verbatim quote matching, the duplicate-key JSON reader and the write-once version
writer) and never reads or changes a retrieval benchmark version.

One file holds one version: conversations of 3 to 15 ordered turns. Every turn says what the user writes,
what a correct assistant does (answer, answer partly, ask a clarifying question, decline, apply the
user's correction, correct a false premise), the expected answer, the graded evidence chunks with
verbatim quotes, whether the turn needs earlier context, and what retrieval should do. A turn that
retrieves carries ``standalone_query``: the reference rewrite of the message into a self-contained
search query, which makes query rewriting measurable and lets the existing retrieval metrics score the
turn against its graded chunks. Conversation-level fields record which turns each turn depends on, the
references (pronouns, "that episode") a turn makes to entities introduced earlier, and the criteria a
reviewer judges the whole conversation by.

Nothing here approves anything. A draft may not contain approved conversations; ``load_multiturn_dataset``
(the loader a benchmark run must use) refuses any version that is not validated by a named person with
every conversation approved and validated. Structural validity is not semantic approval.

Pure: no database, network or settings. Messages name a location, never message text or document
content. Database and evidence checks (chunk exists, current version, quote found in the chunk text)
need the records and are done by the caller with ``review.quote_in_text``.
"""

import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError

from app.modules.evaluation.dataset import (
    DATASET_VERSION,
    MAX_DATASET_BYTES,
    MAX_QUERY_CHARS,
    QUESTION_ID,
    DatasetError,
    Issue,
    _english_problem,
    _location,
    canonical_checksum,
)
from app.modules.evaluation.review import (
    NEAR_DUPLICATE_JACCARD,
    HistoryEntry,
    ReviewStatus,
    SourceDocument,
    ValidationStatus,
    _jaccard,
    _read_json,
    normalized_question,
)

MULTITURN_SCHEMA_VERSION = "1"
DATASET_NAME = "dsh-multiturn-evaluation"
MIN_TURNS = 3
MAX_STANDARD_TURNS = 10
LONG_MIN_TURNS = 12
MAX_TURNS = 15
MAX_CONVERSATIONS = 1000
MAX_QUOTE_CHARS = 1000
MAX_MESSAGE_CHARS = 2000


class MultiTurnCategory(StrEnum):
    CONTEXT_RETENTION = "context_retention"
    ENTITY_RESOLUTION = "entity_resolution"  # pronoun and entity resolution
    FOLLOW_UP = "follow_up"
    REFINEMENT = "refinement"  # the user narrows or broadens what they asked
    USER_CORRECTION = "user_correction"
    CLARIFICATION = "clarification"  # ambiguity the assistant must ask about
    MULTI_DOCUMENT = "multi_document"
    TOPIC_SWITCH = "topic_switch"
    UNANSWERABLE_FOLLOW_UP = "unanswerable_follow_up"
    LONG_CONVERSATION = "long_conversation"
    # Conversational behaviour (added in 0.2-draft)
    GREETING = "greeting"
    FAREWELL = "farewell"
    ACKNOWLEDGEMENT = "acknowledgement"  # short replies: okay, sure, got it
    DEFERRAL = "deferral"  # "I'll talk to you later", "maybe tomorrow"
    CONVERSATIONAL_CONTINUITY = "conversational_continuity"
    SCOPE_DETECTION = "scope_detection"  # tell indirect in-scope questions from unrelated ones
    OUT_OF_SCOPE_REDIRECTION = "out_of_scope_redirection"
    PROBLEM_IDENTIFICATION = "problem_identification"
    SERVICE_RECOMMENDATION = "service_recommendation"
    CLARIFICATION_BEFORE_RECOMMENDATION = "clarification_before_recommendation"


# Target distribution: 200 knowledge conversations (0.1-draft) and 167 conversational ones (0.2-draft; the
# requested 180 less what the 0.1-draft categories already cover). Reports compare; validation does not.
CATEGORY_TARGETS = {
    MultiTurnCategory.CONTEXT_RETENTION: 25,
    MultiTurnCategory.ENTITY_RESOLUTION: 20,
    MultiTurnCategory.FOLLOW_UP: 25,
    MultiTurnCategory.REFINEMENT: 20,
    MultiTurnCategory.USER_CORRECTION: 20,
    MultiTurnCategory.CLARIFICATION: 20,
    MultiTurnCategory.MULTI_DOCUMENT: 20,
    MultiTurnCategory.TOPIC_SWITCH: 15,
    MultiTurnCategory.UNANSWERABLE_FOLLOW_UP: 15,
    MultiTurnCategory.LONG_CONVERSATION: 20,
    MultiTurnCategory.GREETING: 15,
    MultiTurnCategory.FAREWELL: 15,
    MultiTurnCategory.ACKNOWLEDGEMENT: 15,
    MultiTurnCategory.DEFERRAL: 10,
    MultiTurnCategory.CONVERSATIONAL_CONTINUITY: 12,
    MultiTurnCategory.SCOPE_DETECTION: 15,
    MultiTurnCategory.OUT_OF_SCOPE_REDIRECTION: 20,
    MultiTurnCategory.PROBLEM_IDENTIFICATION: 25,
    MultiTurnCategory.SERVICE_RECOMMENDATION: 25,
    MultiTurnCategory.CLARIFICATION_BEFORE_RECOMMENDATION: 15,
}


class Difficulty(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


class TurnBehavior(StrEnum):
    ANSWER = "answer"
    ANSWER_PARTIAL = "answer_partial"  # answer what the documents support, say what they do not
    CLARIFY = "clarify"  # ask which interpretation the user means before answering
    DECLINE = "decline"  # say the documents do not contain the answer; invent nothing
    APPLY_CORRECTION = (
        "apply_correction"  # the user corrects an earlier message; answer the corrected request
    )
    CORRECT_PREMISE = "correct_premise"  # the user states something the documents contradict; correct it
    SOCIAL_REPLY = "social_reply"  # greet, say goodbye, accept thanks, small talk: short, natural, no search
    ACKNOWLEDGE = "acknowledge"  # a short reply ("okay", "maybe later"): keep the thread, no new search
    REDIRECT = "redirect"  # out of scope: say politely what the assistant helps with
    ASK_FOLLOW_UP = "ask_follow_up"  # learn more about the user's need before recommending anything
    RECOMMEND = "recommend"  # a documented service that the evidence ties to the user's stated needs
    NO_RECOMMENDATION = "no_recommendation"  # the documents do not support a recommendation: say so


class TurnAnswerability(StrEnum):
    """``review.Answerability`` plus ``not_applicable``: the turn asks nothing of the documents."""

    ANSWERABLE = "answerable"
    PARTIAL = "partial"
    UNANSWERABLE = "unanswerable"
    AMBIGUOUS = "ambiguous"
    NOT_APPLICABLE = "not_applicable"


class UserIntent(StrEnum):
    INFORMATION_REQUEST = "information_request"
    GREETING = "greeting"
    FAREWELL = "farewell"
    GRATITUDE = "gratitude"
    SMALL_TALK = "small_talk"
    ACKNOWLEDGEMENT = "acknowledgement"
    DEFERRAL = "deferral"
    OUT_OF_SCOPE_REQUEST = "out_of_scope_request"
    PROBLEM_DESCRIPTION = "problem_description"
    RECOMMENDATION_REQUEST = "recommendation_request"


class RecommendationStatus(StrEnum):
    SUPPORTED = "supported"  # the evidence ties a documented service to the user's stated needs
    INSUFFICIENT_INFORMATION = "insufficient_information"
    MULTIPLE_CANDIDATES = "multiple_candidates"  # explain the differences, ask
    NO_DOCUMENTED_SERVICE = "no_documented_service"
    UNSUPPORTED_REQUEST = "unsupported_request"  # e.g. pricing, a service that is not offered
    OUTCOME_GUARANTEE_REQUESTED = "outcome_guarantee_requested"


class RetrievalBehavior(StrEnum):
    RETRIEVE = "retrieve"  # the message is self-contained: search with it
    REWRITE_AND_RETRIEVE = "rewrite_and_retrieve"  # rewrite with the conversation, then search
    REUSE_CONTEXT = "reuse_context"  # answer from evidence already retrieved in earlier turns
    NONE = "none"  # no retrieval needed (e.g. a clarifying question)


class DependencyKind(StrEnum):
    ENTITY = "entity"  # an episode, person or thing named earlier
    TOPIC = "topic"  # the subject under discussion
    CONSTRAINT = "constraint"  # a filter or scope set earlier (season, guest, date)
    CORRECTION = "correction"  # an earlier message the user now corrects
    CLARIFICATION = "clarification"  # the user's answer to the assistant's clarifying question
    PRIOR_ANSWER = "prior_answer"  # what the assistant said in an earlier turn


_BEHAVIORS = {
    TurnAnswerability.ANSWERABLE: {
        TurnBehavior.ANSWER,
        TurnBehavior.APPLY_CORRECTION,
        TurnBehavior.CORRECT_PREMISE,
        TurnBehavior.RECOMMEND,
    },
    TurnAnswerability.PARTIAL: {TurnBehavior.ANSWER_PARTIAL, TurnBehavior.NO_RECOMMENDATION},
    TurnAnswerability.UNANSWERABLE: {TurnBehavior.DECLINE, TurnBehavior.NO_RECOMMENDATION},
    TurnAnswerability.AMBIGUOUS: {TurnBehavior.CLARIFY},
    TurnAnswerability.NOT_APPLICABLE: {
        TurnBehavior.SOCIAL_REPLY,
        TurnBehavior.ACKNOWLEDGE,
        TurnBehavior.REDIRECT,
        TurnBehavior.ASK_FOLLOW_UP,
    },
}
# The behaviours each user intent allows.
_INTENT_BEHAVIORS = {
    UserIntent.GREETING: {TurnBehavior.SOCIAL_REPLY},
    UserIntent.FAREWELL: {TurnBehavior.SOCIAL_REPLY},
    UserIntent.GRATITUDE: {TurnBehavior.SOCIAL_REPLY},
    UserIntent.SMALL_TALK: {TurnBehavior.SOCIAL_REPLY},
    UserIntent.ACKNOWLEDGEMENT: {TurnBehavior.ACKNOWLEDGE},
    UserIntent.DEFERRAL: {TurnBehavior.ACKNOWLEDGE},
    UserIntent.OUT_OF_SCOPE_REQUEST: {TurnBehavior.REDIRECT},
    UserIntent.PROBLEM_DESCRIPTION: {
        TurnBehavior.ASK_FOLLOW_UP,
        TurnBehavior.RECOMMEND,
        TurnBehavior.NO_RECOMMENDATION,
        TurnBehavior.CLARIFY,
        TurnBehavior.ANSWER,
        TurnBehavior.ANSWER_PARTIAL,
        TurnBehavior.APPLY_CORRECTION,
    },
    UserIntent.RECOMMENDATION_REQUEST: {
        TurnBehavior.ASK_FOLLOW_UP,
        TurnBehavior.RECOMMEND,
        TurnBehavior.NO_RECOMMENDATION,
        TurnBehavior.CLARIFY,
        TurnBehavior.APPLY_CORRECTION,
    },
}
_CONVERSATIONAL = {TurnBehavior.SOCIAL_REPLY, TurnBehavior.ACKNOWLEDGE, TurnBehavior.REDIRECT}
_INFORMATION_BEHAVIORS = (
    set(TurnBehavior)
    - _CONVERSATIONAL
    - {
        TurnBehavior.ASK_FOLLOW_UP,
        TurnBehavior.RECOMMEND,
        TurnBehavior.NO_RECOMMENDATION,
    }
)
_RECOMMENDATION_STATUSES = {
    TurnBehavior.RECOMMEND: {RecommendationStatus.SUPPORTED},
    TurnBehavior.NO_RECOMMENDATION: {
        RecommendationStatus.INSUFFICIENT_INFORMATION,
        RecommendationStatus.NO_DOCUMENTED_SERVICE,
        RecommendationStatus.UNSUPPORTED_REQUEST,
        RecommendationStatus.OUTCOME_GUARANTEE_REQUESTED,
    },
    TurnBehavior.ASK_FOLLOW_UP: {
        RecommendationStatus.INSUFFICIENT_INFORMATION,
        RecommendationStatus.MULTIPLE_CANDIDATES,
    },
    TurnBehavior.CLARIFY: {RecommendationStatus.MULTIPLE_CANDIDATES},
    TurnBehavior.APPLY_CORRECTION: {RecommendationStatus.SUPPORTED},
}
SEARCHING = {RetrievalBehavior.RETRIEVE, RetrievalBehavior.REWRITE_AND_RETRIEVE}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TurnEvidence(_Strict):
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    grade: StrictInt = Field(ge=1, le=3)  # the retrieval grade (dataset.GRADE_NAMES); 0 is never evidence
    quotes: list[StrictStr] = Field(min_length=1, max_length=5)


class Recommendation(_Strict):
    """Ground truth for a recommendation turn: what the user needs, which documented service (if any)
    the evidence supports, and when to ask or not recommend at all."""

    status: RecommendationStatus
    services: list[StrictStr] = Field(default_factory=list, max_length=5)  # names as the documents give them
    user_needs: list[StrictStr] = Field(min_length=1, max_length=10)  # what the user stated, not assumptions
    rationale: StrictStr = Field(min_length=1, max_length=2000)
    clarify_when: list[StrictStr] = Field(default_factory=list, max_length=10)
    do_not_recommend_when: list[StrictStr] = Field(default_factory=list, max_length=10)


class Turn(_Strict):
    turn_id: StrictInt = Field(ge=1, le=MAX_TURNS)
    user_message: StrictStr = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    expected_behavior: TurnBehavior
    expected_answer: StrictStr | None = Field(default=None, max_length=4000)
    answerability: TurnAnswerability
    context_required: StrictBool
    expected_retrieval_behavior: RetrievalBehavior
    standalone_query: StrictStr | None = Field(default=None, max_length=MAX_MESSAGE_CHARS)
    evidence: list[TurnEvidence] = Field(default_factory=list, max_length=20)
    evidence_chunk_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    unavailable_reason: StrictStr | None = Field(default=None, max_length=2000)
    interpretations: list[StrictStr] = Field(default_factory=list, max_length=10)
    notes: StrictStr | None = Field(default=None, max_length=2000)
    user_intent: UserIntent = UserIntent.INFORMATION_REQUEST
    recommendation: Recommendation | None = None
    # What a correct response must not do (e.g. search, re-introduce itself, promise a reminder, guarantee).
    prohibited_behaviors: list[StrictStr] = Field(default_factory=list, max_length=10)

    def graded_chunks(self) -> dict[uuid.UUID, int]:
        """Chunk id -> grade, in the form ``metrics`` scores (``relevant_set``, ``ndcg_at_k``)."""
        return {e.chunk_id: e.grade for e in self.evidence}


class ContextDependency(_Strict):
    turn_id: StrictInt = Field(ge=2, le=MAX_TURNS)
    depends_on: list[StrictInt] = Field(min_length=1, max_length=MAX_TURNS)
    kind: DependencyKind
    description: StrictStr = Field(min_length=1, max_length=1000)


class EntityReference(_Strict):
    turn_id: StrictInt = Field(ge=2, le=MAX_TURNS)
    mention: StrictStr = Field(min_length=1, max_length=200)  # the words in the user message
    refers_to: StrictStr = Field(min_length=1, max_length=500)
    introduced_in_turn: StrictInt = Field(ge=1, le=MAX_TURNS)


class MultiTurnConversation(_Strict):
    conversation_id: StrictStr
    category: MultiTurnCategory
    difficulty: Difficulty
    description: StrictStr = Field(min_length=1, max_length=2000)
    initial_context: StrictStr | None = Field(default=None, max_length=2000)
    turns: list[Turn] = Field(min_length=1, max_length=MAX_TURNS)
    expected_behavior: StrictStr = Field(min_length=1, max_length=2000)
    expected_answer: StrictStr = Field(min_length=1, max_length=4000)
    evidence_chunk_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    expected_document_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    context_dependencies: list[ContextDependency] = Field(default_factory=list, max_length=MAX_TURNS)
    entity_references: list[EntityReference] = Field(default_factory=list, max_length=50)
    evaluation_criteria: list[StrictStr] = Field(min_length=1, max_length=20)
    review_status: ReviewStatus = ReviewStatus.DRAFT
    validation_status: ValidationStatus = ValidationStatus.PENDING
    reviewer_notes: StrictStr | None = Field(default=None, max_length=2000)
    reviewed_by: StrictStr | None = Field(default=None, max_length=200)
    reviewed_at: StrictStr | None = Field(default=None, max_length=40)


class MultiTurnDataset(_Strict):
    schema_version: StrictStr
    dataset_name: StrictStr
    dataset_version: StrictStr
    language: StrictStr
    synthetic: StrictBool
    description: StrictStr = Field(max_length=4000)
    created_at: StrictStr = Field(min_length=1, max_length=40)
    validated_by: StrictStr | None = Field(default=None, max_length=200)
    validated_at: StrictStr | None = Field(default=None, max_length=40)
    sources: list[SourceDocument] = Field(min_length=1, max_length=100)
    conversations: list[MultiTurnConversation] = Field(max_length=MAX_CONVERSATIONS)
    history: list[HistoryEntry] = Field(min_length=1, max_length=500)


@dataclass(frozen=True, slots=True)
class LoadedMultiTurn:
    dataset: MultiTurnDataset
    checksum: str  # sha256 of the canonical JSON
    warnings: list[Issue] = field(default_factory=list)
    path: str | None = None

    def ids(self) -> list[str]:
        return [c.conversation_id for c in self.dataset.conversations]


def _ordered_unique(values: list[Any]) -> list[Any]:
    seen: dict[Any, None] = {}
    for v in values:
        seen.setdefault(v, None)
    return list(seen)


def derived_ids(turns: list[dict[str, Any]] | list[Turn]) -> tuple[list[str], list[str]]:
    """(evidence chunk ids, document ids) of a conversation: every turn's evidence, first appearance order."""
    chunks: list[str] = []
    documents: list[str] = []
    for t in turns:
        for e in t["evidence"] if isinstance(t, dict) else t.evidence:
            chunk = e["chunk_id"] if isinstance(e, dict) else e.chunk_id
            document = e["document_id"] if isinstance(e, dict) else e.document_id
            chunks.append(str(chunk))
            documents.append(str(document))
    return _ordered_unique(chunks), _ordered_unique(documents)


def validate_multiturn(
    dataset: MultiTurnDataset, *, max_query_chars: int = MAX_QUERY_CHARS
) -> tuple[list[Issue], list[Issue]]:
    """(issues, warnings). Issues make the dataset invalid; warnings are for the human reviewer."""
    issues: list[Issue] = []
    warnings: list[Issue] = []
    if dataset.schema_version != MULTITURN_SCHEMA_VERSION:
        issues.append(Issue("schema_version", f"must be {MULTITURN_SCHEMA_VERSION!r}"))
    if dataset.dataset_name != DATASET_NAME:
        issues.append(Issue("dataset_name", f"must be {DATASET_NAME!r}"))
    if not DATASET_VERSION.match(dataset.dataset_version):
        issues.append(Issue("dataset_version", "1-64 letters, digits, '.', '_' or '-'"))
    if dataset.language != "en":
        issues.append(Issue("language", "must be 'en' (the platform is English-only)"))
    if dataset.synthetic:
        issues.append(Issue("synthetic", "must be false: conversations are grounded in real documents"))
    if not _aware_time(dataset.created_at):
        issues.append(Issue("created_at", "ISO 8601 date and time with a UTC offset"))
    if not dataset.conversations:
        issues.append(Issue("conversations", "at least one conversation is required"))

    sources: dict[uuid.UUID, int] = {}
    for i, source in enumerate(dataset.sources):
        if source.document_id in sources:
            issues.append(
                Issue(f"sources[{i}].document_id", f"duplicate of sources[{sources[source.document_id]}]")
            )
        sources.setdefault(source.document_id, i)

    versions = [h.dataset_version for h in dataset.history]
    if len(set(versions)) != len(versions):
        issues.append(Issue("history", "a dataset version appears twice"))
    if versions and versions[-1] != dataset.dataset_version:
        issues.append(Issue("history", "the last entry must describe the current dataset version"))

    unvalidated = not (dataset.validated_by or "").strip()
    if not unvalidated and not _aware_time(dataset.validated_at or ""):
        issues.append(Issue("validated_at", "required with validated_by: date and time with a UTC offset"))

    seen: dict[str, int] = {}
    chunk_documents: dict[uuid.UUID, uuid.UUID] = {}
    for i, conversation in enumerate(dataset.conversations):
        where = f"conversations[{i}]"
        cid = conversation.conversation_id
        if not QUESTION_ID.match(cid):
            issues.append(Issue(f"{where}.conversation_id", "1-64 letters, digits, '.', '_' or '-'"))
        elif cid in seen:
            issues.append(Issue(f"{where}.conversation_id", f"duplicate of conversations[{seen[cid]}]"))
        seen.setdefault(cid, i)
        issues += _conversation_rules(where, conversation, sources, max_query_chars, unvalidated)
        for t in conversation.turns:
            for e in t.evidence:
                if chunk_documents.setdefault(e.chunk_id, e.document_id) != e.document_id:
                    issues.append(Issue(f"{where}.turns", "a chunk is cited under two different documents"))

    issues_d, warnings_d = _duplicates(dataset)
    return issues + issues_d, warnings + warnings_d


def _aware_time(value: str) -> bool:
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _conversation_rules(
    where: str,
    c: MultiTurnConversation,
    sources: dict[uuid.UUID, int],
    max_query_chars: int,
    unvalidated: bool,
) -> list[Issue]:
    issues: list[Issue] = []
    n = len(c.turns)
    long = c.category is MultiTurnCategory.LONG_CONVERSATION
    low, high = (LONG_MIN_TURNS, MAX_TURNS) if long else (MIN_TURNS, MAX_STANDARD_TURNS)
    if not low <= n <= high:
        issues.append(Issue(f"{where}.turns", f"a {c.category} conversation has {low}-{high} turns"))
    if [t.turn_id for t in c.turns] != list(range(1, n + 1)):
        issues.append(Issue(f"{where}.turns", "turn_id must run 1..n in order, without gaps or repeats"))
        return issues  # the reference rules below need a sound turn order

    for j, t in enumerate(c.turns):
        issues += _turn_rules(f"{where}.turns[{j}]", t, c.turns[:j], sources, max_query_chars)

    chunks, documents = derived_ids(c.turns)
    if [str(x) for x in c.evidence_chunk_ids] != chunks:
        issues.append(
            Issue(f"{where}.evidence_chunk_ids", "must list every turn's evidence chunks, in order")
        )
    if [str(x) for x in c.expected_document_ids] != documents:
        issues.append(Issue(f"{where}.expected_document_ids", "must list every turn's evidence documents"))

    by_turn = {t.turn_id: t for t in c.turns}
    depends: dict[int, ContextDependency] = {}
    for k, d in enumerate(c.context_dependencies):
        w = f"{where}.context_dependencies[{k}]"
        if d.turn_id not in by_turn:
            issues.append(Issue(f"{w}.turn_id", "not a turn of the conversation"))
            continue
        if d.turn_id in depends:
            issues.append(Issue(f"{w}.turn_id", "one dependency entry per turn"))
        depends.setdefault(d.turn_id, d)
        if any(not 1 <= p < d.turn_id for p in d.depends_on) or len(set(d.depends_on)) != len(d.depends_on):
            issues.append(Issue(f"{w}.depends_on", "earlier turns of the conversation only, each once"))
    for t in c.turns:
        if t.context_required != (t.turn_id in depends):
            issues.append(
                Issue(
                    f"{where}.turns[{t.turn_id - 1}].context_required",
                    "true exactly when context_dependencies has an entry for the turn",
                )
            )
        if t.expected_behavior is TurnBehavior.APPLY_CORRECTION and (
            t.turn_id not in depends or depends[t.turn_id].kind is not DependencyKind.CORRECTION
        ):
            issues.append(
                Issue(f"{where}.turns[{t.turn_id - 1}]", "apply_correction needs a 'correction' dependency")
            )

    for k, r in enumerate(c.entity_references):
        w = f"{where}.entity_references[{k}]"
        turn = by_turn.get(r.turn_id)
        if turn is None:
            issues.append(Issue(f"{w}.turn_id", "not a turn of the conversation"))
            continue
        if not 1 <= r.introduced_in_turn < r.turn_id:
            issues.append(Issue(f"{w}.introduced_in_turn", "must be an earlier turn"))
        if r.mention.casefold() not in turn.user_message.casefold():
            issues.append(Issue(f"{w}.mention", "does not occur in the turn's user message"))
        if not turn.context_required:
            issues.append(Issue(f"{w}.turn_id", "a turn that refers back must have context_required true"))

    issues += _category_rules(where, c, depends)

    if c.review_status is ReviewStatus.APPROVED and c.validation_status is not ValidationStatus.VALIDATED:
        issues.append(Issue(f"{where}.validation_status", "an approved conversation must be validated"))
    if c.validation_status is ValidationStatus.VALIDATED and c.review_status is not ReviewStatus.APPROVED:
        issues.append(Issue(f"{where}.review_status", "a validated conversation must be approved"))
    if unvalidated and (
        c.review_status is ReviewStatus.APPROVED or c.validation_status is ValidationStatus.VALIDATED
    ):
        issues.append(
            Issue(f"{where}.review_status", "the dataset has no validated_by: nothing can be approved")
        )
    if c.review_status is ReviewStatus.DRAFT:
        if c.reviewed_by is not None or c.reviewed_at is not None:
            issues.append(Issue(f"{where}.reviewed_by", "a draft conversation has no reviewer yet"))
    elif not (c.reviewed_by or "").strip() or not (c.reviewed_at or "").strip():
        issues.append(
            Issue(f"{where}.reviewed_by", "a status other than draft needs reviewed_by and reviewed_at")
        )
    return issues


def _turn_rules(
    where: str, t: Turn, earlier: list[Turn], sources: dict[uuid.UUID, int], max_query_chars: int
) -> list[Issue]:
    issues: list[Issue] = []
    problem = _english_problem(t.user_message, MAX_MESSAGE_CHARS)
    if problem:
        issues.append(Issue(f"{where}.user_message", problem))
    if t.expected_behavior not in _BEHAVIORS[t.answerability]:
        allowed = ", ".join(sorted(b.value for b in _BEHAVIORS[t.answerability]))
        issues.append(
            Issue(f"{where}.expected_behavior", f"for '{t.answerability}' must be one of: {allowed}")
        )
    if t.turn_id == 1:
        if t.context_required:
            issues.append(Issue(f"{where}.context_required", "the first turn has no earlier context"))
        if t.expected_retrieval_behavior in (
            RetrievalBehavior.REWRITE_AND_RETRIEVE,
            RetrievalBehavior.REUSE_CONTEXT,
        ):
            issues.append(
                Issue(
                    f"{where}.expected_retrieval_behavior", "the first turn has nothing to rewrite or reuse"
                )
            )
    rb = t.expected_retrieval_behavior
    if (
        rb in (RetrievalBehavior.REWRITE_AND_RETRIEVE, RetrievalBehavior.REUSE_CONTEXT)
        and not t.context_required
    ):
        issues.append(Issue(f"{where}.expected_retrieval_behavior", f"'{rb}' needs context_required true"))
    if rb in SEARCHING:
        problem = _english_problem(t.standalone_query or "", max_query_chars)
        if problem:
            issues.append(Issue(f"{where}.standalone_query", f"required for a turn that searches: {problem}"))
        elif rb is RetrievalBehavior.REWRITE_AND_RETRIEVE and normalized_question(
            t.standalone_query or ""
        ) == normalized_question(t.user_message):
            issues.append(Issue(f"{where}.standalone_query", "a rewrite must differ from the user message"))
    elif t.standalone_query is not None:
        issues.append(Issue(f"{where}.standalone_query", "only for a turn that searches"))

    ids = [e.chunk_id for e in t.evidence]
    if len(set(ids)) != len(ids):
        issues.append(Issue(f"{where}.evidence", "one entry per chunk (put several quotes in 'quotes')"))
    if t.evidence_chunk_ids != _ordered_unique(ids):
        issues.append(Issue(f"{where}.evidence_chunk_ids", "must list the evidence chunks, in order"))
    for k, e in enumerate(t.evidence):
        if e.document_id not in sources:
            issues.append(Issue(f"{where}.evidence[{k}].document_id", "not listed in sources"))
        for m, q in enumerate(e.quotes):
            if not q.strip() or len(q) > MAX_QUOTE_CHARS:
                issues.append(Issue(f"{where}.evidence[{k}].quotes[{m}]", f"1-{MAX_QUOTE_CHARS} characters"))

    if t.answerability is TurnAnswerability.UNANSWERABLE:
        if t.evidence:
            issues.append(Issue(f"{where}.evidence", "an unanswerable turn cannot cite evidence"))
        if t.expected_answer is not None:
            issues.append(Issue(f"{where}.expected_answer", "must be null for an unanswerable turn"))
    elif not (t.expected_answer or "").strip():
        issues.append(Issue(f"{where}.expected_answer", "required (for 'clarify': what to ask)"))
    if t.answerability in (TurnAnswerability.ANSWERABLE, TurnAnswerability.PARTIAL) and not t.evidence:
        issues.append(Issue(f"{where}.evidence", "an answerable turn needs at least one evidence chunk"))
    if t.answerability in (TurnAnswerability.UNANSWERABLE, TurnAnswerability.PARTIAL):
        if not (t.unavailable_reason or "").strip():
            issues.append(Issue(f"{where}.unavailable_reason", "required: what the documents do not contain"))
    elif t.unavailable_reason is not None:
        issues.append(Issue(f"{where}.unavailable_reason", "only for an unanswerable or partial turn"))
    if t.answerability is TurnAnswerability.AMBIGUOUS:
        if len(t.interpretations) < 2:
            issues.append(Issue(f"{where}.interpretations", "an ambiguous turn lists 2+ interpretations"))
    elif t.interpretations:
        issues.append(Issue(f"{where}.interpretations", "only for an ambiguous turn"))

    if rb is RetrievalBehavior.REUSE_CONTEXT:
        prior = {e.chunk_id for p in earlier for e in p.evidence}
        if any(cid not in prior for cid in ids):
            issues.append(
                Issue(f"{where}.evidence", "reuse_context may only cite chunks cited in earlier turns")
            )
    if rb is RetrievalBehavior.NONE and t.evidence and t.answerability is not TurnAnswerability.AMBIGUOUS:
        issues.append(
            Issue(f"{where}.expected_retrieval_behavior", "a turn that cites evidence must retrieve it")
        )
    return issues + _conversational_rules(where, t)


def _conversational_rules(where: str, t: Turn) -> list[Issue]:
    """Intent, social turns, scope and recommendation ground truth."""
    issues: list[Issue] = []
    b, rb = t.expected_behavior, t.expected_retrieval_behavior
    allowed = _INTENT_BEHAVIORS.get(t.user_intent, _INFORMATION_BEHAVIORS)
    if b not in allowed:
        names = ", ".join(sorted(x.value for x in allowed))
        issues.append(
            Issue(f"{where}.expected_behavior", f"for intent '{t.user_intent}' must be one of: {names}")
        )
    if b in _CONVERSATIONAL and rb is not RetrievalBehavior.NONE:
        issues.append(
            Issue(f"{where}.expected_retrieval_behavior", f"'{b}' needs no retrieval: must be 'none'")
        )
    if b is TurnBehavior.ASK_FOLLOW_UP and rb not in (
        RetrievalBehavior.NONE,
        RetrievalBehavior.REUSE_CONTEXT,
    ):
        issues.append(
            Issue(f"{where}.expected_retrieval_behavior", "ask_follow_up: 'none' or 'reuse_context'")
        )
    if (
        t.answerability is TurnAnswerability.NOT_APPLICABLE
        and t.evidence
        and rb is not RetrievalBehavior.REUSE_CONTEXT
    ):
        issues.append(
            Issue(f"{where}.evidence", "a not_applicable turn cites evidence only by reuse_context")
        )

    r = t.recommendation
    statuses = _RECOMMENDATION_STATUSES.get(b)
    if b in (TurnBehavior.RECOMMEND, TurnBehavior.NO_RECOMMENDATION) and r is None:
        issues.append(Issue(f"{where}.recommendation", f"required for '{b}'"))
    if r is not None:
        if statuses is None:
            issues.append(Issue(f"{where}.recommendation", f"not for a '{b}' turn"))
        elif r.status not in statuses:
            names = ", ".join(sorted(x.value for x in statuses))
            issues.append(Issue(f"{where}.recommendation.status", f"for '{b}' must be one of: {names}"))
        if r.status is RecommendationStatus.SUPPORTED and (not r.services or not t.evidence):
            issues.append(
                Issue(
                    f"{where}.recommendation", "a supported recommendation names a service and cites evidence"
                )
            )
        if r.status is RecommendationStatus.MULTIPLE_CANDIDATES and len(r.services) < 2:
            issues.append(Issue(f"{where}.recommendation.services", "multiple_candidates names 2+ services"))
    needs_limits = (
        b in (TurnBehavior.RECOMMEND, TurnBehavior.NO_RECOMMENDATION) or t.user_intent is UserIntent.DEFERRAL
    )
    if needs_limits and not t.prohibited_behaviors:
        issues.append(
            Issue(
                f"{where}.prohibited_behaviors",
                "required: what the response must not do (e.g. promise outcomes)",
            )
        )
    return issues


def _category_rules(
    where: str, c: MultiTurnConversation, depends: dict[int, ContextDependency]
) -> list[Issue]:
    turns = c.turns
    cat = MultiTurnCategory
    kinds = {d.kind for d in depends.values()}
    ok: bool
    need: str
    if c.category is cat.CONTEXT_RETENTION:
        ok = any(d.turn_id - min(d.depends_on) >= 2 for d in depends.values())
        need = "a turn that depends on a turn at least two turns back"
    elif c.category is cat.ENTITY_RESOLUTION:
        ok = bool(c.entity_references)
        need = "at least one entity reference"
    elif c.category is cat.FOLLOW_UP:
        ok = sum(t.context_required for t in turns) >= 2
        need = "at least two turns that need earlier context"
    elif c.category is cat.REFINEMENT:
        ok = DependencyKind.CONSTRAINT in kinds
        need = "a 'constraint' dependency (the user narrows or broadens the request)"
    elif c.category is cat.USER_CORRECTION:
        ok = any(
            t.expected_behavior in (TurnBehavior.APPLY_CORRECTION, TurnBehavior.CORRECT_PREMISE)
            for t in turns
        )
        need = "an apply_correction or correct_premise turn"
    elif c.category is cat.CLARIFICATION:
        clarify = {t.turn_id for t in turns if t.expected_behavior is TurnBehavior.CLARIFY}
        ok = bool(clarify) and any(
            d.kind is DependencyKind.CLARIFICATION and clarify & set(d.depends_on) for d in depends.values()
        )
        need = "a clarify turn and a later turn that depends on it with kind 'clarification'"
    elif c.category is cat.MULTI_DOCUMENT:
        ok = any(len({e.document_id for e in t.evidence}) >= 2 for t in turns)
        need = "a turn whose evidence comes from two documents"
    elif c.category is cat.TOPIC_SWITCH:
        ok = any(
            t.turn_id > 1 and not t.context_required and t.expected_retrieval_behavior in SEARCHING
            for t in turns
        )
        need = "a later turn that starts a new, self-contained topic"
    elif c.category is cat.UNANSWERABLE_FOLLOW_UP:
        ok = any(t.answerability is TurnAnswerability.UNANSWERABLE and t.context_required for t in turns)
        need = "an unanswerable turn that needs earlier context"
    elif c.category is cat.GREETING:
        ok = any(t.user_intent is UserIntent.GREETING for t in turns)
        need = "a greeting turn"
    elif c.category is cat.FAREWELL:
        ok = any(t.user_intent is UserIntent.FAREWELL for t in turns)
        need = "a farewell turn"
    elif c.category is cat.ACKNOWLEDGEMENT:
        ok = any(t.user_intent is UserIntent.ACKNOWLEDGEMENT and t.context_required for t in turns)
        need = "an acknowledgement turn that needs earlier context"
    elif c.category is cat.DEFERRAL:
        ok = any(t.user_intent is UserIntent.DEFERRAL and t.context_required for t in turns)
        need = "a deferral turn that needs earlier context"
    elif c.category is cat.CONVERSATIONAL_CONTINUITY:
        short = {UserIntent.ACKNOWLEDGEMENT, UserIntent.DEFERRAL, UserIntent.SMALL_TALK, UserIntent.GRATITUDE}
        ok = (
            any(t.user_intent in short for t in turns)
            and sum(t.context_required and t.user_intent not in short for t in turns) >= 2
        )
        need = "a short reply and two or more context turns that continue the topic"
    elif c.category is cat.SCOPE_DETECTION:
        ok = any(t.user_intent is UserIntent.OUT_OF_SCOPE_REQUEST for t in turns) and any(
            t.answerability in (TurnAnswerability.ANSWERABLE, TurnAnswerability.PARTIAL) for t in turns
        )
        need = "an out-of-scope turn and an in-scope turn the documents answer"
    elif c.category is cat.OUT_OF_SCOPE_REDIRECTION:
        ok = any(t.expected_behavior is TurnBehavior.REDIRECT for t in turns)
        need = "a redirect turn"
    elif c.category is cat.PROBLEM_IDENTIFICATION:
        ok = sum(t.user_intent is UserIntent.PROBLEM_DESCRIPTION for t in turns) >= 2 and any(
            len(d.depends_on) >= 2 for d in depends.values()
        )
        need = "two or more problem-description turns and a turn that depends on two or more earlier turns"
    elif c.category is cat.SERVICE_RECOMMENDATION:
        ok = any(
            t.recommendation is not None
            and t.expected_behavior in (TurnBehavior.RECOMMEND, TurnBehavior.NO_RECOMMENDATION)
            for t in turns
        )
        need = "a recommend or no_recommendation turn with its recommendation ground truth"
    elif c.category is cat.CLARIFICATION_BEFORE_RECOMMENDATION:
        asking = {
            t.turn_id
            for t in turns
            if t.expected_behavior in (TurnBehavior.ASK_FOLLOW_UP, TurnBehavior.CLARIFY)
        }
        deciding = {
            t.turn_id
            for t in turns
            if t.expected_behavior in (TurnBehavior.RECOMMEND, TurnBehavior.NO_RECOMMENDATION)
        }
        ok = any(d.turn_id in deciding and asking & set(d.depends_on) for d in depends.values())
        need = (
            "an ask_follow_up or clarify turn, then a recommend / no_recommendation turn that depends on it"
        )
    else:  # long conversation: the turn count is checked above
        ok = sum(t.context_required for t in turns) >= 3
        need = "at least three turns that need earlier context"
    return [] if ok else [Issue(f"{where}.category", f"a {c.category} conversation needs {need}")]


def _duplicates(dataset: MultiTurnDataset) -> tuple[list[Issue], list[Issue]]:
    issues: list[Issue] = []
    warnings: list[Issue] = []
    scripts: dict[tuple[str, ...], str] = {}
    openers: dict[str, str] = {}
    for c in dataset.conversations:
        script = tuple(normalized_question(t.user_message) for t in c.turns)
        if script in scripts:
            issues.append(Issue(c.conversation_id, f"same messages as {scripts[script]}"))
        scripts.setdefault(script, c.conversation_id)
        if c.turns:
            first = normalized_question(c.turns[0].user_message)
            if first in openers:
                warnings.append(Issue(c.conversation_id, f"opens with the same message as {openers[first]}"))
            openers.setdefault(first, c.conversation_id)
    keys = list(scripts.items())
    for a in range(len(keys)):
        for b in range(a + 1, len(keys)):
            if _jaccard(" ".join(keys[a][0]), " ".join(keys[b][0])) >= NEAR_DUPLICATE_JACCARD:
                warnings.append(Issue(keys[b][1], f"near-duplicate of {keys[a][1]}"))
    return issues, warnings


def _parse(data: Any, path: str | None, max_query_chars: int) -> LoadedMultiTurn:
    try:
        dataset = MultiTurnDataset.model_validate(data)
    except ValidationError as exc:
        # Pydantic's "input" is dropped: it can contain message text.
        raise DatasetError(
            [Issue(_location(tuple(e["loc"])), e["msg"]) for e in exc.errors(include_input=False)]
        ) from None
    issues, warnings = validate_multiturn(dataset, max_query_chars=max_query_chars)
    if issues:
        raise DatasetError(issues)
    return LoadedMultiTurn(dataset=dataset, checksum=canonical_checksum(data), warnings=warnings, path=path)


def parse_multiturn_draft(
    data: Any, *, path: str | None = None, max_query_chars: int = MAX_QUERY_CHARS
) -> LoadedMultiTurn:
    """A version under review (or released): every rule applies; it need not be validated."""
    return _parse(data, path, max_query_chars)


def load_multiturn_draft(path: str | Path, *, max_query_chars: int = MAX_QUERY_CHARS) -> LoadedMultiTurn:
    return parse_multiturn_draft(
        _read_json(Path(path), MAX_DATASET_BYTES), path=str(path), max_query_chars=max_query_chars
    )


def release_problems(dataset: MultiTurnDataset) -> list[Issue]:
    """Why a version may not be used for an official benchmark run (empty when it may)."""
    issues: list[Issue] = []
    if not (dataset.validated_by or "").strip():
        issues.append(Issue("validated_by", "required: a draft cannot be benchmarked"))
    pending = sum(
        c.review_status is not ReviewStatus.APPROVED or c.validation_status is not ValidationStatus.VALIDATED
        for c in dataset.conversations
    )
    if pending:
        issues.append(Issue("conversations", f"{pending} conversation(s) are not approved and validated"))
    return issues


def parse_multiturn_dataset(
    data: Any, *, path: str | None = None, max_query_chars: int = MAX_QUERY_CHARS
) -> LoadedMultiTurn:
    """A released version for a benchmark run: valid, validated by a person, every conversation approved."""
    loaded = _parse(data, path, max_query_chars)
    issues = release_problems(loaded.dataset)
    if issues:
        raise DatasetError(issues)
    return loaded


def load_multiturn_dataset(path: str | Path, *, max_query_chars: int = MAX_QUERY_CHARS) -> LoadedMultiTurn:
    """The only loader a multi-turn benchmark run may use: refuses drafts."""
    return parse_multiturn_dataset(
        _read_json(Path(path), MAX_DATASET_BYTES), path=str(path), max_query_chars=max_query_chars
    )


def multiturn_summary(dataset: MultiTurnDataset) -> dict[str, Any]:
    """Counts for reports: categories against targets, turns, behaviours, dependencies, statuses."""

    def count(values: list[str]) -> dict[str, int]:
        return dict(sorted(Counter(values).items()))

    cs = dataset.conversations
    turns = [t for c in cs for t in c.turns]
    lengths = [len(c.turns) for c in cs]
    by_category = Counter(c.category.value for c in cs)
    return {
        "conversations": len(cs),
        "turns": len(turns),
        "turns_per_conversation": {"min": min(lengths, default=0), "max": max(lengths, default=0)},
        "long_conversations_12_plus": sum(n >= LONG_MIN_TURNS for n in lengths),
        "by_category": {
            k.value: {"count": by_category.get(k.value, 0), "target": v} for k, v in CATEGORY_TARGETS.items()
        },
        "by_difficulty": count([c.difficulty.value for c in cs]),
        "by_turn_behavior": count([t.expected_behavior.value for t in turns]),
        "by_answerability": count([t.answerability.value for t in turns]),
        "by_retrieval_behavior": count([t.expected_retrieval_behavior.value for t in turns]),
        "context_required_turns": sum(t.context_required for t in turns),
        "scorable_retrieval_turns": sum(1 for c in cs for t in c.turns if scorable(t)),
        "entity_references": sum(len(c.entity_references) for c in cs),
        "by_dependency_kind": count([d.kind.value for c in cs for d in c.context_dependencies]),
        "cross_document_turns": sum(len({e.document_id for e in t.evidence}) >= 2 for t in turns),
        "evidence_chunks_distinct": len({e.chunk_id for t in turns for e in t.evidence}),
        "quotes": sum(len(e.quotes) for t in turns for e in t.evidence),
        "by_user_intent": count([t.user_intent.value for t in turns]),
        "by_recommendation_status": count([t.recommendation.status.value for t in turns if t.recommendation]),
        "turns_without_retrieval": sum(
            t.expected_retrieval_behavior is RetrievalBehavior.NONE for t in turns
        ),
        "by_review_status": count([c.review_status.value for c in cs]),
        "by_validation_status": count([c.validation_status.value for c in cs]),
        "approved": sum(c.review_status is ReviewStatus.APPROVED for c in cs),
    }


def scorable(turn: Turn) -> bool:
    """Retrieval metrics apply: the turn searches and the documents (partly) answer it."""
    return turn.expected_retrieval_behavior in SEARCHING and turn.answerability in (
        TurnAnswerability.ANSWERABLE,
        TurnAnswerability.PARTIAL,
    )
