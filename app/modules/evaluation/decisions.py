"""Human review decisions for retrieval benchmark datasets (Stage 3.8.6 Phase H).

A decisions file records what a named person decided about each question of one dataset version:
accept, correct (with the requested correction), remove (with the reason), or still pending. It is kept
apart from the dataset and its review manifest, which are immutable once written, and it is bound to
the exact dataset it judges (version and canonical checksum).

Rules that keep the decisions human and complete:

* any decision other than ``pending`` needs a reviewer who has confirmed their identity, and a
  timestamp; a reviewer name that describes a model, assistant or automated system is refused;
* a question with no entry is pending: silence is never approval;
* ``apply_decisions`` checks a candidate next version against the decisions: an accepted or pending
  question must be unchanged, a corrected one must have changed, a removed one must be gone, and no
  question may be added. It returns one change record per question for the changelog. A decision
  never approves anything: accepted questions become ``reviewed``; a pending question that was
  already ``reviewed`` in the base and is unchanged keeps that review (reviewer and time carried, so
  a new version never drops a recorded human decision); everything else stays ``draft``;
* ``release_plan`` checks that a version may be released as validated: no correction or removal is
  outstanding and every question carries a human review (accepted now, or carried unchanged).
  Approval itself (``approved``/``validated`` and the dataset's ``validated_by``) is set by the
  release step that a person runs.

Pure: no database, network or settings. Messages name a location, never query text.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, ValidationError

from app.modules.evaluation.dataset import (
    DatasetError,
    Issue,
    LoadedDataset,
    _location,
    canonical_checksum,
)
from app.modules.evaluation.review import (
    MAX_REVIEW_BYTES,
    ReviewStatus,
    ValidationStatus,
    _read_json,
)

DECISIONS_SCHEMA_VERSION = "1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# The system that generated a dataset must not review it: refuse names that describe one.
_NOT_A_PERSON = re.compile(
    r"\b(claude|anthropic|assistant|chatgpt|gpt|llm|ai|bot|model|automated|automation|system|script)\b",
    re.IGNORECASE,
)
_STATUS_FIELDS = {"review_status", "validation_status", "reviewer_notes", "reviewed_by", "reviewed_at"}


class Decision(StrEnum):
    PENDING = "pending"
    ACCEPT = "accept"
    CORRECT = "correct"
    REMOVE = "remove"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Reviewer(_Strict):
    name: StrictStr = Field(min_length=1, max_length=200)
    role: StrictStr | None = Field(default=None, max_length=200)
    identity_confirmed: StrictBool = False


class QuestionDecision(_Strict):
    question_id: StrictStr = Field(min_length=1, max_length=64)
    decision: Decision = Decision.PENDING
    notes: StrictStr | None = Field(default=None, max_length=2000)
    correction: StrictStr | None = Field(default=None, max_length=4000)
    decided_at: StrictStr | None = Field(default=None, max_length=40)


class ReviewDecisions(_Strict):
    schema_version: StrictStr
    dataset_version: StrictStr
    dataset_checksum: StrictStr
    reviewer: Reviewer | None = None
    decisions: list[QuestionDecision] = Field(default_factory=list, max_length=2000)


@dataclass(frozen=True, slots=True)
class LoadedDecisions:
    decisions: ReviewDecisions
    checksum: str
    path: str | None = None
    by_question: dict[str, QuestionDecision] = field(default_factory=dict)

    def decision_for(self, question_id: str) -> Decision:
        entry = self.by_question.get(question_id)
        return entry.decision if entry else Decision.PENDING


def _aware_time(value: str) -> bool:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def reviewer_name_problem(name: str) -> str | None:
    """Why a reviewer name is not acceptable, or None. Never echoes the name."""
    if not name.strip():
        return "required"
    if _NOT_A_PERSON.search(name):
        return "must name the human reviewer, not a model, assistant or automated system"
    return None


def validate_decisions(decisions: ReviewDecisions, loaded: LoadedDataset) -> list[Issue]:
    """Problems of a decisions file against the dataset version it judges."""
    return validate_decisions_for(
        decisions,
        version=loaded.dataset.dataset_version,
        checksum=loaded.checksum,
        ids=[q.id for q in loaded.dataset.questions],
    )


def validate_decisions_for(
    decisions: ReviewDecisions, *, version: str, checksum: str, ids: list[str]
) -> list[Issue]:
    """The same rules for any versioned dataset whose items have ids (``question_id`` holds the item id,
    e.g. a multi-turn conversation id)."""
    issues: list[Issue] = []
    if decisions.schema_version != DECISIONS_SCHEMA_VERSION:
        issues.append(Issue("schema_version", f"must be {DECISIONS_SCHEMA_VERSION!r}"))
    if decisions.dataset_version != version:
        issues.append(Issue("dataset_version", "differs from the dataset's version"))
    if not _SHA256.match(decisions.dataset_checksum):
        issues.append(Issue("dataset_checksum", "must be a lowercase SHA-256 hex digest"))
    elif decisions.dataset_checksum != checksum:
        issues.append(
            Issue("dataset_checksum", "differs from the dataset's canonical checksum (wrong version)")
        )

    known = set(ids)
    seen: dict[str, int] = {}
    decided = False
    for i, d in enumerate(decisions.decisions):
        where = f"decisions[{i}]"
        if d.question_id in seen:
            issues.append(Issue(f"{where}.question_id", f"duplicate of decisions[{seen[d.question_id]}]"))
        seen.setdefault(d.question_id, i)
        if d.question_id not in known:
            issues.append(Issue(f"{where}.question_id", "not a question of the dataset"))
        if d.decision is Decision.PENDING:
            if d.decided_at is not None or d.correction is not None:
                issues.append(Issue(where, "a pending decision has no decided_at and no correction"))
            continue
        decided = True
        if d.decided_at is None or not _aware_time(d.decided_at):
            issues.append(Issue(f"{where}.decided_at", "required: ISO 8601 date and time with a UTC offset"))
        if d.decision is Decision.CORRECT and not (d.correction or "").strip():
            issues.append(Issue(f"{where}.correction", "required: what to change and why"))
        if d.decision is not Decision.CORRECT and d.correction is not None:
            issues.append(Issue(f"{where}.correction", "only for a 'correct' decision"))
        if d.decision is Decision.REMOVE and not (d.notes or "").strip():
            issues.append(Issue(f"{where}.notes", "required: why the question is removed"))

    if decided:
        reviewer = decisions.reviewer
        if reviewer is None:
            issues.append(Issue("reviewer", "required once any decision is made"))
        else:
            problem = reviewer_name_problem(reviewer.name)
            if problem:
                issues.append(Issue("reviewer.name", problem))
            if not reviewer.identity_confirmed:
                issues.append(
                    Issue("reviewer.identity_confirmed", "the reviewer must confirm their identity")
                )
    return issues


def parse_decisions(data: Any, loaded: LoadedDataset, *, path: str | None = None) -> LoadedDecisions:
    """Validate a parsed decisions file against its dataset. Raises ``DatasetError`` with every problem."""
    return parse_decisions_for(
        data,
        version=loaded.dataset.dataset_version,
        checksum=loaded.checksum,
        ids=[q.id for q in loaded.dataset.questions],
        path=path,
    )


def parse_decisions_for(
    data: Any, *, version: str, checksum: str, ids: list[str], path: str | None = None
) -> LoadedDecisions:
    """``parse_decisions`` for any versioned dataset whose items have ids."""
    try:
        decisions = ReviewDecisions.model_validate(data)
    except ValidationError as exc:
        issues = [Issue(_location(tuple(e["loc"])), e["msg"]) for e in exc.errors(include_input=False)]
        raise DatasetError(issues) from None
    issues = validate_decisions_for(decisions, version=version, checksum=checksum, ids=ids)
    if issues:
        raise DatasetError(issues)
    return LoadedDecisions(
        decisions=decisions,
        checksum=canonical_checksum(data),
        path=path,
        by_question={d.question_id: d for d in decisions.decisions},
    )


def load_decisions(path: str | Path, loaded: LoadedDataset) -> LoadedDecisions:
    return parse_decisions(_read_json(Path(path), MAX_REVIEW_BYTES), loaded, path=str(path))


def template(loaded: LoadedDataset) -> dict[str, Any]:
    """An empty decisions file for a dataset version: every question pending, no reviewer."""
    return template_for(
        loaded.dataset.dataset_version, loaded.checksum, [q.id for q in loaded.dataset.questions]
    )


def template_for(version: str, checksum: str, ids: list[str]) -> dict[str, Any]:
    """An empty decisions file for any versioned dataset whose items have ids."""
    return {
        "schema_version": DECISIONS_SCHEMA_VERSION,
        "dataset_version": version,
        "dataset_checksum": checksum,
        "reviewer": None,
        "decisions": [{"question_id": i, "decision": "pending"} for i in ids],
    }


def decision_summary(loaded_decisions: LoadedDecisions, loaded: LoadedDataset) -> dict[str, int]:
    """Counts per decision over every dataset question (a question without an entry is pending)."""
    counts = {d.value: 0 for d in Decision}
    for q in loaded.dataset.questions:
        counts[loaded_decisions.decision_for(q.id).value] += 1
    return counts


def question_content(dataset_question: dict[str, Any], review_question: dict[str, Any]) -> dict[str, Any]:
    """What a question says and cites, without its review state: the part a decision is about."""
    return {
        "dataset": dataset_question,
        "review": {k: v for k, v in review_question.items() if k not in _STATUS_FIELDS},
    }


def _summary(dq: dict[str, Any], rq: dict[str, Any]) -> dict[str, Any]:
    return {
        "query": dq.get("query"),
        "category": dq.get("category"),
        "review_category": rq.get("review_category"),
        "answerability": rq.get("answerability"),
        "expected_answer": rq.get("expected_answer"),
        "labels": [{"chunk_id": c["chunk_id"], "grade": c["grade"]} for c in dq.get("relevant_chunks", [])],
        "evidence": [{"chunk_id": e["chunk_id"], "quote": e["quote"]} for e in rq.get("evidence", [])],
    }


def _carried(decision: Decision, changed: bool, base_review: dict[str, Any]) -> tuple[str, str] | None:
    """The (reviewer, time) an unchanged, undecided question keeps from its base version, if reviewed."""
    if decision is not Decision.PENDING or changed:
        return None
    if base_review.get("review_status") not in (ReviewStatus.REVIEWED, ReviewStatus.APPROVED):
        return None
    by, at = base_review.get("reviewed_by"), base_review.get("reviewed_at")
    return (by, at) if by and at else None


def apply_decisions(
    base_dataset: dict[str, Any],
    base_manifest: dict[str, Any],
    decisions: LoadedDecisions,
    new_dataset: dict[str, Any],
    new_manifest: dict[str, Any],
) -> tuple[list[Issue], list[dict[str, Any]]]:
    """(issues, change records) of a candidate next version against the decisions on its base version.

    Inputs are plain JSON objects (as written to disk). The base must be the version the decisions
    judge. Issues mean the candidate does not follow the decisions and must not be written."""
    issues: list[Issue] = []
    if canonical_checksum(base_dataset) != decisions.decisions.dataset_checksum:
        return [Issue("decisions", "do not belong to this base dataset version")], []

    def index(dataset: dict[str, Any], manifest: dict[str, Any]) -> dict[str, tuple[dict, dict]]:
        reviews = {r["id"]: r for r in manifest.get("questions", [])}
        return {q["id"]: (q, reviews.get(q["id"], {})) for q in dataset.get("questions", [])}

    base, new = index(base_dataset, base_manifest), index(new_dataset, new_manifest)
    reviewer = decisions.decisions.reviewer
    records: list[dict[str, Any]] = []
    for qid, (bdq, brq) in base.items():
        entry = decisions.by_question.get(qid)
        decision = decisions.decision_for(qid)
        candidate = new.get(qid)
        changed = candidate is not None and question_content(*candidate) != question_content(bdq, brq)
        if decision is Decision.REMOVE:
            if candidate is not None:
                issues.append(Issue(qid, "decided 'remove' but still present"))
        elif candidate is None:
            issues.append(Issue(qid, f"removed without a 'remove' decision (decision: {decision})"))
        elif decision is Decision.CORRECT and not changed:
            issues.append(Issue(qid, "decided 'correct' but unchanged"))
        elif decision in (Decision.ACCEPT, Decision.PENDING) and changed:
            issues.append(Issue(qid, f"changed without a 'correct' decision (decision: {decision})"))

        if candidate is not None:
            nrq = candidate[1]
            if nrq.get("validation_status", "pending") != ValidationStatus.PENDING:
                issues.append(Issue(qid, "a decision never validates: validation_status must stay 'pending'"))
            carried = _carried(decision, changed, brq)
            want = ReviewStatus.REVIEWED if decision is Decision.ACCEPT or carried else ReviewStatus.DRAFT
            if nrq.get("review_status", "draft") != want:
                issues.append(Issue(qid, f"review_status must be '{want}' after a '{decision}' decision"))
            if decision is Decision.ACCEPT and entry is not None and reviewer is not None:
                if nrq.get("reviewed_by") != reviewer.name or nrq.get("reviewed_at") != entry.decided_at:
                    issues.append(Issue(qid, "reviewed_by and reviewed_at must come from the decision"))
            if carried and (nrq.get("reviewed_by"), nrq.get("reviewed_at")) != carried:
                issues.append(
                    Issue(qid, "an unchanged reviewed question keeps its recorded reviewer and time")
                )

        records.append(
            {
                "question_id": qid,
                "decision": decision.value,
                "reviewer": reviewer.name if reviewer and decision is not Decision.PENDING else None,
                "decided_at": entry.decided_at if entry else None,
                "reason": (entry.correction or entry.notes) if entry else None,
                "notes": entry.notes if entry else None,
                "changed": changed,
                "original": _summary(bdq, brq),
                "new": _summary(*candidate) if candidate is not None and changed else None,
            }
        )
    for qid in new:
        if qid not in base:
            issues.append(Issue(qid, "added without a decision: new questions need their own review"))
    return issues, records


def release_plan(
    base_dataset: dict[str, Any], base_manifest: dict[str, Any], decisions: LoadedDecisions
) -> tuple[list[Issue], dict[str, tuple[str, str]]]:
    """(issues, question id -> (reviewed_by, reviewed_at)) for releasing ``base`` unchanged as validated.

    Every question must carry a human review: accepted in these decisions, or pending and already
    reviewed in the base (carried). Corrections and removals must be made in a new draft first."""
    issues: list[Issue] = []
    if canonical_checksum(base_dataset) != decisions.decisions.dataset_checksum:
        return [Issue("decisions", "do not belong to this base dataset version")], {}
    reviewer = decisions.decisions.reviewer
    if reviewer is None or not reviewer.identity_confirmed or reviewer_name_problem(reviewer.name):
        issues.append(Issue("reviewer", "a release needs recorded decisions by a confirmed human reviewer"))
    reviews = {r["id"]: r for r in base_manifest.get("questions", [])}
    plan: dict[str, tuple[str, str]] = {}
    unreviewed = 0
    for q in base_dataset.get("questions", []):
        qid = q["id"]
        decision = decisions.decision_for(qid)
        if decision in (Decision.CORRECT, Decision.REMOVE):
            issues.append(
                Issue(qid, f"decided '{decision}': make the change in a new draft before releasing")
            )
            continue
        entry = decisions.by_question.get(qid)
        if decision is Decision.ACCEPT and entry is not None and entry.decided_at and reviewer is not None:
            plan[qid] = (reviewer.name, entry.decided_at)
            continue
        carried = _carried(decision, False, reviews.get(qid, {}))
        if carried:
            plan[qid] = carried
        else:
            unreviewed += 1
    if unreviewed:
        issues.append(Issue("questions", f"{unreviewed} question(s) have no human review yet"))
    return issues, plan
