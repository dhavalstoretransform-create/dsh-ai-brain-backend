"""Review manifests for retrieval benchmark datasets (Stage 3.8.6 Phase H): schema, rules, versioning.

A benchmark dataset (``evaluation.dataset``, schema 1) holds what the runner scores: queries and graded
chunk labels. A review manifest is a companion file that holds what a person needs to judge those labels
and that the runner does not use:

* the expected answer, written from the cited evidence, and the verbatim evidence quotes;
* a finer review category and a four-way answerability (answerable, partial, unanswerable, ambiguous);
* multi-turn structure (conversation, turn, the turn it depends on, a standalone rewrite);
* what a partial question can and cannot answer, and the interpretations of an ambiguous one;
* the review status and validation status of each question, and the dataset's change history.

The manifest names the exact dataset it describes (version and canonical checksum), so a change to any
query or label makes it stale. Nothing here approves anything: statuses are set by a person, and a dataset
without ``validated_by`` may not contain approved questions. Structural validity is not semantic approval.

Pure: no database, network or settings. Messages name a location, never query text or document content.
Database and evidence checks (chunk exists, current version, verified index, quote found in the chunk text)
need the records and are done by the caller with ``quote_in_text``.
"""

import json
import re
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError

from app.modules.evaluation.dataset import (
    DATASET_VERSION,
    MAX_DATASET_BYTES,
    QUESTION_ID,
    Category,
    Dataset,
    DatasetError,
    Issue,
    LoadedDataset,
    _location,
    _no_duplicate_keys,
    canonical_checksum,
    validate_dataset,
)

REVIEW_SCHEMA_VERSION = "1"
MAX_REVIEW_BYTES = 5_000_000
MAX_QUOTE_CHARS = 1000
NEAR_DUPLICATE_JACCARD = 0.85
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_WORD = re.compile(r"[a-z0-9]+")


class ReviewCategory(StrEnum):
    DIRECT_FACT = "direct_fact"
    MULTI_PASSAGE = "multi_passage"
    CROSS_DOCUMENT = "cross_document"
    SPECIFIC_DETAIL = "specific_detail"
    FOLLOW_UP = "follow_up"
    STANDALONE = "standalone"  # reads like a follow-up but is complete on its own
    UNANSWERABLE = "unanswerable"
    PARTIAL = "partial"
    AMBIGUOUS = "ambiguous"


class Answerability(StrEnum):
    ANSWERABLE = "answerable"
    PARTIAL = "partial"
    UNANSWERABLE = "unanswerable"
    AMBIGUOUS = "ambiguous"


class ReviewStatus(StrEnum):
    DRAFT = "draft"
    REVIEWED = "reviewed"
    NEEDS_CORRECTION = "needs_correction"
    APPROVED = "approved"
    REJECTED = "rejected"


class ValidationStatus(StrEnum):
    PENDING = "pending"
    VALIDATED = "validated"
    REJECTED = "rejected"


# The answerability each review category implies (follow-ups are answerable once their context is known).
_IMPLIED = {
    ReviewCategory.UNANSWERABLE: Answerability.UNANSWERABLE,
    ReviewCategory.PARTIAL: Answerability.PARTIAL,
    ReviewCategory.AMBIGUOUS: Answerability.AMBIGUOUS,
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Evidence(_Strict):
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    quote: StrictStr = Field(min_length=1, max_length=MAX_QUOTE_CHARS)


class Ambiguity(_Strict):
    interpretations: list[StrictStr] = Field(max_length=10)
    clarification: StrictStr = Field(min_length=1, max_length=1000)


class Conversation(_Strict):
    id: StrictStr = Field(min_length=1, max_length=64)
    turn: StrictInt = Field(ge=1, le=20)
    depends_on: StrictStr | None = None
    standalone_rewrite: StrictStr | None = Field(default=None, max_length=2000)


class ReviewQuestion(_Strict):
    id: StrictStr
    review_category: ReviewCategory
    answerability: Answerability
    expected_answer: StrictStr | None = Field(default=None, max_length=4000)
    supported_parts: list[StrictStr] = Field(default_factory=list, max_length=20)
    unsupported_parts: list[StrictStr] = Field(default_factory=list, max_length=20)
    unavailable_reason: StrictStr | None = Field(default=None, max_length=2000)
    ambiguity: Ambiguity | None = None
    conversation: Conversation | None = None
    evidence: list[Evidence] = Field(default_factory=list, max_length=50)
    review_status: ReviewStatus = ReviewStatus.DRAFT
    validation_status: ValidationStatus = ValidationStatus.PENDING
    reviewer_notes: StrictStr | None = Field(default=None, max_length=2000)
    # Who set a status other than draft, and when (from a recorded decisions file; see decisions.py).
    reviewed_by: StrictStr | None = Field(default=None, max_length=200)
    reviewed_at: StrictStr | None = Field(default=None, max_length=40)


class SourceDocument(_Strict):
    document_id: uuid.UUID
    version_id: uuid.UUID
    slug: StrictStr = Field(min_length=1, max_length=200)


class HistoryEntry(_Strict):
    dataset_version: StrictStr
    date: StrictStr = Field(min_length=1, max_length=40)
    summary: StrictStr = Field(min_length=1, max_length=2000)
    previous_dataset_checksum: StrictStr | None = None


class ReviewManifest(_Strict):
    schema_version: StrictStr
    dataset_version: StrictStr
    dataset_checksum: StrictStr
    created_at: StrictStr = Field(min_length=1, max_length=40)
    description: StrictStr = Field(max_length=4000)
    sources: list[SourceDocument] = Field(min_length=1, max_length=100)
    questions: list[ReviewQuestion] = Field(max_length=2000)
    history: list[HistoryEntry] = Field(min_length=1, max_length=500)


@dataclass(frozen=True, slots=True)
class LoadedReview:
    manifest: ReviewManifest
    checksum: str
    warnings: list[Issue] = field(default_factory=list)
    path: str | None = None


def normalized_question(text: str) -> str:
    """Case, punctuation and spacing removed: two questions equal here are duplicates."""
    return " ".join(_WORD.findall(text.casefold()))


def quote_in_text(quote: str, text: str) -> bool:
    """True when the quote occurs in the text, ignoring differences in whitespace only."""
    needle = " ".join(quote.split())
    return bool(needle) and needle in " ".join(text.split())


def _jaccard(a: str, b: str) -> float:
    x, y = set(a.split()), set(b.split())
    return len(x & y) / len(x | y) if x | y else 1.0


def validate_review(manifest: ReviewManifest, loaded: LoadedDataset) -> tuple[list[Issue], list[Issue]]:
    """(issues, warnings) of the manifest against the dataset it describes. Issues make it invalid."""
    issues: list[Issue] = []
    warnings: list[Issue] = []
    dataset = loaded.dataset
    if manifest.schema_version != REVIEW_SCHEMA_VERSION:
        issues.append(Issue("schema_version", f"must be {REVIEW_SCHEMA_VERSION!r}"))
    if manifest.dataset_version != dataset.dataset_version:
        issues.append(Issue("dataset_version", "differs from the dataset's version"))
    if not DATASET_VERSION.match(manifest.dataset_version):
        issues.append(Issue("dataset_version", "1-64 letters, digits, '.', '_' or '-'"))
    if not _SHA256.match(manifest.dataset_checksum):
        issues.append(Issue("dataset_checksum", "must be a lowercase SHA-256 hex digest"))
    elif manifest.dataset_checksum != loaded.checksum:
        issues.append(
            Issue("dataset_checksum", "differs from the dataset's canonical checksum (stale manifest)")
        )

    sources: dict[uuid.UUID, int] = {}
    for i, source in enumerate(manifest.sources):
        if source.document_id in sources:
            issues.append(
                Issue(f"sources[{i}].document_id", f"duplicate of sources[{sources[source.document_id]}]")
            )
        sources.setdefault(source.document_id, i)

    versions = [h.dataset_version for h in manifest.history]
    if len(set(versions)) != len(versions):
        issues.append(Issue("history", "a dataset version appears twice"))
    if versions and versions[-1] != manifest.dataset_version:
        issues.append(Issue("history", "the last entry must describe the current dataset version"))

    dataset_questions = {q.id: q for q in dataset.questions}
    seen: dict[str, int] = {}
    for i, rq in enumerate(manifest.questions):
        if rq.id in seen:
            issues.append(Issue(f"questions[{i}].id", f"duplicate of questions[{seen[rq.id]}]"))
        seen.setdefault(rq.id, i)
    missing = [qid for qid in dataset_questions if qid not in seen]
    extra = [rq.id for rq in manifest.questions if rq.id not in dataset_questions]
    if missing:
        issues.append(Issue("questions", f"{len(missing)} dataset question(s) have no review entry"))
    for qid in extra:
        issues.append(Issue(f"questions[{seen[qid]}].id", "not a question of the dataset"))

    for document_id in {label.document_id for q in dataset.questions for label in q.relevant_chunks} | {
        label.document_id for q in dataset.questions for label in q.relevant_documents
    }:
        if document_id not in sources:
            issues.append(Issue("sources", "a document labelled in the dataset is not listed in sources"))
            break

    unvalidated = not (dataset.validated_by or "").strip()
    for i, rq in enumerate(manifest.questions):
        dq = dataset_questions.get(rq.id)
        if dq is None or not QUESTION_ID.match(rq.id):
            continue
        issues += _question_rules(f"questions[{i}]", rq, dq, sources, unvalidated)

    issues += _conversation_rules(manifest)

    normalized: dict[str, str] = {}
    for q in dataset.questions:
        key = normalized_question(q.query)
        if key in normalized:
            issues.append(Issue(f"questions[{seen.get(q.id, '?')}]", f"same question as {normalized[key]}"))
        normalized.setdefault(key, q.id)
    keys = list(normalized.items())
    for a in range(len(keys)):
        for b in range(a + 1, len(keys)):
            if _jaccard(keys[a][0], keys[b][0]) >= NEAR_DUPLICATE_JACCARD:
                warnings.append(Issue(keys[b][1], f"near-duplicate of {keys[a][1]}"))
    return issues, warnings


def _question_rules(
    where: str, rq: ReviewQuestion, dq: Any, sources: dict[uuid.UUID, int], unvalidated: bool
) -> list[Issue]:
    issues: list[Issue] = []
    implied = _IMPLIED.get(rq.review_category, Answerability.ANSWERABLE)
    if rq.answerability is not implied:
        issues.append(
            Issue(f"{where}.answerability", f"must be '{implied}' for category '{rq.review_category}'")
        )
    if (rq.answerability is Answerability.UNANSWERABLE) == dq.answerable:
        issues.append(Issue(f"{where}.answerability", "disagrees with the dataset's 'answerable'"))
    if rq.review_category is ReviewCategory.CROSS_DOCUMENT and dq.category is not Category.MULTI_DOCUMENT:
        issues.append(Issue(f"{where}.review_category", "a cross_document question must be 'multi_document'"))

    positive = {label.chunk_id: label for label in dq.relevant_chunks if label.grade >= 1}
    cited = {e.chunk_id for e in rq.evidence}
    if rq.answerability is Answerability.UNANSWERABLE:
        if rq.evidence:
            issues.append(Issue(f"{where}.evidence", "an unanswerable question cannot cite evidence"))
        if rq.expected_answer is not None:
            issues.append(Issue(f"{where}.expected_answer", "must be null for an unanswerable question"))
        if not (rq.unavailable_reason or "").strip():
            issues.append(Issue(f"{where}.unavailable_reason", "required: why the documents cannot answer"))
        if rq.supported_parts or rq.unsupported_parts:
            issues.append(Issue(f"{where}.supported_parts", "only for a partial question"))
    else:
        if not (rq.expected_answer or "").strip():
            issues.append(
                Issue(f"{where}.expected_answer", "required for a question the documents can answer")
            )
        if not rq.evidence:
            issues.append(Issue(f"{where}.evidence", "at least one evidence quote is required"))
        for j, e in enumerate(rq.evidence):
            label = positive.get(e.chunk_id)
            if label is None:
                issues.append(
                    Issue(f"{where}.evidence[{j}].chunk_id", "not a chunk graded 1-3 in the dataset")
                )
            elif label.document_id != e.document_id:
                issues.append(Issue(f"{where}.evidence[{j}].document_id", "differs from the dataset label"))
            if e.document_id not in sources:
                issues.append(Issue(f"{where}.evidence[{j}].document_id", "not listed in sources"))
        for chunk_id, label in positive.items():
            if label.grade >= 2 and chunk_id not in cited:
                issues.append(Issue(f"{where}.evidence", "every chunk graded 2-3 needs an evidence quote"))
                break
        if rq.review_category is ReviewCategory.MULTI_PASSAGE and len(cited) < 2:
            issues.append(
                Issue(f"{where}.evidence", "a multi_passage question needs evidence from 2+ chunks")
            )
        if (
            rq.review_category is ReviewCategory.CROSS_DOCUMENT
            and len({e.document_id for e in rq.evidence}) < 2
        ):
            issues.append(
                Issue(f"{where}.evidence", "a cross_document question needs evidence from 2 documents")
            )
        if rq.unavailable_reason is not None and rq.answerability is not Answerability.PARTIAL:
            issues.append(Issue(f"{where}.unavailable_reason", "only for unanswerable or partial questions"))

    if rq.answerability is Answerability.PARTIAL:
        if not rq.supported_parts or not rq.unsupported_parts:
            issues.append(
                Issue(f"{where}.supported_parts", "a partial question lists what can and cannot be answered")
            )
        if not (rq.unavailable_reason or "").strip():
            issues.append(Issue(f"{where}.unavailable_reason", "required: why the rest cannot be answered"))
    elif rq.answerability is not Answerability.UNANSWERABLE and (rq.supported_parts or rq.unsupported_parts):
        issues.append(Issue(f"{where}.supported_parts", "only for a partial question"))

    if rq.answerability is Answerability.AMBIGUOUS:
        if rq.ambiguity is None or len(rq.ambiguity.interpretations) < 2:
            issues.append(Issue(f"{where}.ambiguity", "an ambiguous question needs 2+ interpretations"))
    elif rq.ambiguity is not None:
        issues.append(Issue(f"{where}.ambiguity", "only for an ambiguous question"))

    if rq.review_status is ReviewStatus.APPROVED and rq.validation_status is not ValidationStatus.VALIDATED:
        issues.append(Issue(f"{where}.validation_status", "an approved question must be validated"))
    if rq.validation_status is ValidationStatus.VALIDATED and rq.review_status is not ReviewStatus.APPROVED:
        issues.append(Issue(f"{where}.review_status", "a validated question must be approved"))
    if unvalidated and (
        rq.review_status is ReviewStatus.APPROVED or rq.validation_status is ValidationStatus.VALIDATED
    ):
        issues.append(
            Issue(f"{where}.review_status", "the dataset has no validated_by: nothing can be approved")
        )
    if rq.review_status is ReviewStatus.DRAFT:
        if rq.reviewed_by is not None or rq.reviewed_at is not None:
            issues.append(Issue(f"{where}.reviewed_by", "a draft question has no reviewer yet"))
    elif not (rq.reviewed_by or "").strip() or not (rq.reviewed_at or "").strip():
        issues.append(
            Issue(f"{where}.reviewed_by", "a status other than draft needs reviewed_by and reviewed_at")
        )
    return issues


def _conversation_rules(manifest: ReviewManifest) -> list[Issue]:
    issues: list[Issue] = []
    index = {rq.id: i for i, rq in enumerate(manifest.questions)}
    conversations: dict[str, list[tuple[int, ReviewQuestion]]] = {}
    for i, rq in enumerate(manifest.questions):
        where = f"questions[{i}]"
        c = rq.conversation
        if rq.review_category is ReviewCategory.FOLLOW_UP and (c is None or c.turn < 2):
            issues.append(
                Issue(f"{where}.conversation", "a follow_up question needs a conversation turn 2 or later")
            )
        if c is None:
            continue
        conversations.setdefault(c.id, []).append((i, rq))
        if c.turn >= 2 and rq.review_category is not ReviewCategory.FOLLOW_UP:
            issues.append(Issue(f"{where}.review_category", "a later conversation turn must be 'follow_up'"))
        if c.turn == 1:
            if c.depends_on is not None or c.standalone_rewrite is not None:
                issues.append(Issue(f"{where}.conversation", "the first turn depends on nothing"))
            continue
        if not (c.standalone_rewrite or "").strip():
            issues.append(Issue(f"{where}.conversation.standalone_rewrite", "required for a follow-up"))
        target = index.get(c.depends_on or "")
        if target is None:
            issues.append(Issue(f"{where}.conversation.depends_on", "must name a question of the manifest"))
            continue
        tc = manifest.questions[target].conversation
        if tc is None or tc.id != c.id or tc.turn != c.turn - 1:
            issues.append(
                Issue(
                    f"{where}.conversation.depends_on", "must be the previous turn of the same conversation"
                )
            )
    for cid, members in conversations.items():
        turns = sorted(rq.conversation.turn for _, rq in members if rq.conversation)
        if turns != list(range(1, len(turns) + 1)) or len(turns) < 2:
            issues.append(Issue(f"conversation {cid}", "turns must run 1..n without gaps or repeats, n >= 2"))
    return issues


def parse_draft_dataset(data: Any, *, path: str | None = None) -> LoadedDataset:
    """A dataset under review: every dataset rule applies except that ``validated_by`` may still be
    missing. The runner never uses this (``dataset.load_dataset`` keeps refusing an unvalidated
    non-synthetic dataset), so a draft can be reviewed but not scored."""
    try:
        dataset = Dataset.model_validate(data)
    except ValidationError as exc:
        issues = [Issue(_location(tuple(e["loc"])), e["msg"]) for e in exc.errors(include_input=False)]
        raise DatasetError(issues) from None
    issues = [i for i in validate_dataset(dataset) if i.location != "validated_by"]
    if issues:
        raise DatasetError(issues)
    return LoadedDataset(dataset=dataset, checksum=canonical_checksum(data), path=path)


def load_draft_dataset(path: str | Path) -> LoadedDataset:
    return parse_draft_dataset(_read_json(Path(path), MAX_DATASET_BYTES), path=str(path))


def _read_json(file: Path, limit: int) -> Any:
    raw = file.read_bytes()
    if len(raw) > limit:
        raise DatasetError([Issue("(file)", f"larger than {limit} bytes")])
    try:
        return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_no_duplicate_keys)
    except UnicodeDecodeError:
        raise DatasetError([Issue("(file)", "not UTF-8")]) from None
    except json.JSONDecodeError as exc:
        raise DatasetError(
            [Issue("(file)", f"not valid JSON (line {exc.lineno}, column {exc.colno})")]
        ) from None


def parse_review(data: Any, loaded: LoadedDataset, *, path: str | None = None) -> LoadedReview:
    """Validate a parsed manifest against its dataset. Raises ``DatasetError`` with every problem."""
    try:
        manifest = ReviewManifest.model_validate(data)
    except ValidationError as exc:
        issues = [Issue(_location(tuple(e["loc"])), e["msg"]) for e in exc.errors(include_input=False)]
        raise DatasetError(issues) from None
    issues, warnings = validate_review(manifest, loaded)
    if issues:
        raise DatasetError(issues)
    return LoadedReview(manifest=manifest, checksum=canonical_checksum(data), warnings=warnings, path=path)


def load_review(path: str | Path, loaded: LoadedDataset) -> LoadedReview:
    return parse_review(_read_json(Path(path), MAX_REVIEW_BYTES), loaded, path=str(path))


def review_summary(manifest: ReviewManifest) -> dict[str, Any]:
    """Counts for a review report: categories, answerability, statuses, conversations."""

    def count(values: list[str]) -> dict[str, int]:
        return {v: values.count(v) for v in sorted(set(values))}

    qs = manifest.questions
    return {
        "questions": len(qs),
        "by_review_category": count([q.review_category.value for q in qs]),
        "by_answerability": count([q.answerability.value for q in qs]),
        "by_review_status": count([q.review_status.value for q in qs]),
        "by_validation_status": count([q.validation_status.value for q in qs]),
        "conversations": len({q.conversation.id for q in qs if q.conversation}),
        "approved": sum(q.review_status is ReviewStatus.APPROVED for q in qs),
    }


def serialize(data: Any) -> str:
    """Deterministic file text: sorted keys, two-space indent, UTF-8, trailing newline."""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, indent=2) + "\n"


def write_new_version(path: str | Path, data: Any) -> Path:
    """Write a dataset or manifest version that does not exist yet. An existing file is never replaced."""
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    with open(file, "x", encoding="utf-8", newline="\n") as handle:  # "x": fails if the file exists
        handle.write(serialize(data))
    return file
