"""Versioned retrieval benchmark datasets (Stage 3.8.6): schema, loading, checksum, validation.

A dataset is one JSON file (format in docs/stage-3/STAGE_3_8_6_RETRIEVAL_EVALUATION.md). Gold labels
are graded chunk judgements made by a person against real chunk records; this module never creates
labels. Validation messages name a location (``questions[3].relevant_chunks[0].grade``), never the
query text or any document content.
"""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError

from app.modules.retrieval.query import normalize_query

SCHEMA_VERSION = "1"
MAX_DATASET_BYTES = 5_000_000
MAX_QUESTIONS = 2000
MAX_QUERY_CHARS = 2000  # the default QUERY_EMBEDDING_MAX_QUERY_CHARS; the runner checks the configured one
QUESTION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DATASET_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LETTER = re.compile(r"[^\W\d_]")
_LATIN = re.compile(r"[A-Za-z\u00c0-\u024f]")


class Category(StrEnum):
    FACTUAL = "factual"
    TOPIC = "topic"
    EPISODE = "episode"
    PLATFORM_HELP = "platform_help"
    PARAPHRASE = "paraphrase"
    MULTI_DOCUMENT = "multi_document"
    UNANSWERABLE = "unanswerable"


GRADE_NAMES = {0: "not relevant", 1: "partially relevant", 2: "relevant", 3: "highly relevant"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ChunkLabel(_Strict):
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    grade: StrictInt = Field(ge=0, le=3)
    note: StrictStr | None = Field(default=None, max_length=1000)


class DocumentLabel(_Strict):
    document_id: uuid.UUID
    grade: StrictInt = Field(ge=0, le=3)
    note: StrictStr | None = Field(default=None, max_length=1000)


class Question(_Strict):
    id: StrictStr
    query: StrictStr
    category: Category
    answerable: StrictBool
    relevant_chunks: list[ChunkLabel] = Field(default_factory=list, max_length=200)
    relevant_documents: list[DocumentLabel] = Field(default_factory=list, max_length=200)
    notes: StrictStr | None = Field(default=None, max_length=2000)

    def graded_chunks(self) -> dict[uuid.UUID, int]:
        return {label.chunk_id: label.grade for label in self.relevant_chunks}


class Dataset(_Strict):
    schema_version: StrictStr
    dataset_version: StrictStr
    language: StrictStr
    synthetic: StrictBool
    description: StrictStr = Field(max_length=4000)
    validated_by: StrictStr | None = Field(default=None, max_length=200)
    validated_at: StrictStr | None = Field(default=None, max_length=40)
    questions: list[Question] = Field(max_length=MAX_QUESTIONS)


@dataclass(frozen=True, slots=True)
class Issue:
    location: str
    message: str

    def __str__(self) -> str:
        return f"{self.location}: {self.message}"


class DatasetError(ValueError):
    def __init__(self, issues: list[Issue]):
        self.issues = issues
        super().__init__(f"{len(issues)} dataset problem(s): " + "; ".join(str(i) for i in issues[:5]))


@dataclass(frozen=True, slots=True)
class LoadedDataset:
    dataset: Dataset
    checksum: str  # sha256 of the canonical JSON (key order and whitespace do not matter)
    path: str | None = None


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    duplicates = sorted({k for k in keys if keys.count(k) > 1})
    if duplicates:
        raise DatasetError([Issue("(json)", f"duplicate key(s) {', '.join(duplicates)}")])
    return dict(pairs)


def canonical_checksum(data: Any) -> str:
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _location(loc: tuple[Any, ...]) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out or "(dataset)"


def parse_dataset(
    data: Any, *, path: str | None = None, max_query_chars: int = MAX_QUERY_CHARS
) -> LoadedDataset:
    """Validate parsed JSON. Raises ``DatasetError`` with every problem found."""
    try:
        dataset = Dataset.model_validate(data)
    except ValidationError as exc:
        # Pydantic's "input" field is dropped: it can contain query text.
        issues = [Issue(_location(tuple(e["loc"])), e["msg"]) for e in exc.errors(include_input=False)]
        raise DatasetError(issues) from None
    issues = validate_dataset(dataset, max_query_chars=max_query_chars)
    if issues:
        raise DatasetError(issues)
    return LoadedDataset(dataset=dataset, checksum=canonical_checksum(data), path=path)


def load_dataset(path: str | Path, *, max_query_chars: int = MAX_QUERY_CHARS) -> LoadedDataset:
    file = Path(path)
    raw = file.read_bytes()
    if len(raw) > MAX_DATASET_BYTES:
        raise DatasetError([Issue("(file)", f"larger than {MAX_DATASET_BYTES} bytes")])
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_no_duplicate_keys)
    except UnicodeDecodeError:
        raise DatasetError([Issue("(file)", "not UTF-8")]) from None
    except json.JSONDecodeError as exc:
        raise DatasetError(
            [Issue("(file)", f"not valid JSON (line {exc.lineno}, column {exc.colno})")]
        ) from None
    return parse_dataset(data, path=str(file), max_query_chars=max_query_chars)


def _english_problem(query: str, max_chars: int) -> str | None:
    text = normalize_query(query)
    if not text:
        return "empty after normalisation"
    if len(text) > max_chars:
        return f"longer than {max_chars} characters after normalisation"
    letters = _LETTER.findall(text)
    if not letters or len(_LATIN.findall(text)) / len(letters) < 0.9:
        return "not English (Latin-script) text"
    return None


def validate_dataset(dataset: Dataset, *, max_query_chars: int = MAX_QUERY_CHARS) -> list[Issue]:
    """Cross-field rules the schema cannot express (see the module docstring)."""
    issues: list[Issue] = []
    if dataset.schema_version != SCHEMA_VERSION:
        issues.append(Issue("schema_version", f"must be {SCHEMA_VERSION!r}"))
    if not DATASET_VERSION.match(dataset.dataset_version):
        issues.append(Issue("dataset_version", "1-64 letters, digits, '.', '_' or '-'"))
    if dataset.language != "en":
        issues.append(Issue("language", "must be 'en' (the platform is English-only)"))
    if not dataset.synthetic and not (dataset.validated_by or "").strip():
        issues.append(
            Issue("validated_by", "required for a non-synthetic dataset (who validated the labels)")
        )
    if not dataset.questions:
        issues.append(Issue("questions", "at least one question is required"))
    seen_ids: dict[str, int] = {}
    for i, question in enumerate(dataset.questions):
        where = f"questions[{i}]"
        if not QUESTION_ID.match(question.id):
            issues.append(Issue(f"{where}.id", "1-64 letters, digits, '.', '_' or '-'"))
        elif question.id in seen_ids:
            issues.append(Issue(f"{where}.id", f"duplicate of questions[{seen_ids[question.id]}]"))
        else:
            seen_ids[question.id] = i
        problem = _english_problem(question.query, max_query_chars)
        if problem:
            issues.append(Issue(f"{where}.query", problem))
        if question.answerable == (question.category is Category.UNANSWERABLE):
            issues.append(
                Issue(f"{where}.answerable", "must be false exactly when the category is 'unanswerable'")
            )
        chunk_ids: dict[uuid.UUID, int] = {}
        for j, label in enumerate(question.relevant_chunks):
            if label.chunk_id in chunk_ids:
                issues.append(
                    Issue(
                        f"{where}.relevant_chunks[{j}].chunk_id",
                        f"duplicate of relevant_chunks[{chunk_ids[label.chunk_id]}]",
                    )
                )
            chunk_ids.setdefault(label.chunk_id, j)
        document_ids: dict[uuid.UUID, int] = {}
        for j, label in enumerate(question.relevant_documents):
            if label.document_id in document_ids:
                issues.append(
                    Issue(
                        f"{where}.relevant_documents[{j}].document_id",
                        f"duplicate of relevant_documents[{document_ids[label.document_id]}]",
                    )
                )
            document_ids.setdefault(label.document_id, j)
        positive_chunks = [label for label in question.relevant_chunks if label.grade >= 1]
        positive_documents = [label for label in question.relevant_documents if label.grade >= 1]
        if question.answerable:
            if not positive_chunks:
                issues.append(
                    Issue(
                        f"{where}.relevant_chunks",
                        "an answerable question needs at least one chunk graded 1-3",
                    )
                )
            if (
                question.category is Category.MULTI_DOCUMENT
                and len({c.document_id for c in positive_chunks}) < 2
            ):
                issues.append(
                    Issue(
                        f"{where}.relevant_chunks",
                        "a multi_document question needs relevant chunks from 2+ documents",
                    )
                )
        elif positive_chunks or positive_documents:
            issues.append(
                Issue(
                    f"{where}.relevant_chunks",
                    "an unanswerable question cannot have chunks or documents graded 1-3 (grade 0 only)",
                )
            )
    return issues
