"""Stage 3.8.6 evaluation dataset: schema, cross-field rules, loading and checksum (pure)."""

import copy
import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.modules.evaluation.dataset import (
    MAX_DATASET_BYTES,
    Category,
    DatasetError,
    canonical_checksum,
    load_dataset,
    parse_dataset,
)

FIXTURE = Path(__file__).resolve().parents[2] / "evaluation" / "datasets" / "synthetic-fixture-v0.json"
DOC_A, DOC_B = uuid.uuid4(), uuid.uuid4()


def label(grade: int = 2, document: uuid.UUID = DOC_A, **extra: Any) -> dict[str, Any]:
    return {"chunk_id": str(uuid.uuid4()), "document_id": str(document), "grade": grade, **extra}


def question(qid: str = "q-1", **override: Any) -> dict[str, Any]:
    return {
        "id": qid,
        "query": "How long does a coaching session last?",
        "category": "factual",
        "answerable": True,
        "relevant_chunks": [label(3)],
    } | override


def dataset(*questions: dict[str, Any], **override: Any) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "dataset_version": "unit-v1",
        "language": "en",
        "synthetic": True,
        "description": "unit test",
        "questions": list(questions) or [question()],
    } | override


def problems(data: dict[str, Any]) -> list[str]:
    with pytest.raises(DatasetError) as caught:
        parse_dataset(data)
    return [str(issue) for issue in caught.value.issues]


def test_a_valid_dataset_loads_with_its_questions() -> None:
    loaded = parse_dataset(
        dataset(
            question(),
            question(
                "q-2",
                category="multi_document",
                relevant_chunks=[label(2), label(1, DOC_B)],
                relevant_documents=[{"document_id": str(DOC_B), "grade": 2}],
            ),
            question("q-3", category="unanswerable", answerable=False, relevant_chunks=[label(0)]),
        )
    )
    questions = loaded.dataset.questions
    assert [q.category for q in questions] == [
        Category.FACTUAL,
        Category.MULTI_DOCUMENT,
        Category.UNANSWERABLE,
    ]
    assert questions[0].graded_chunks() == {questions[0].relevant_chunks[0].chunk_id: 3}
    assert len(loaded.checksum) == 64


def test_the_committed_synthetic_fixture_is_valid_and_marked_synthetic() -> None:
    loaded = load_dataset(FIXTURE)
    assert loaded.dataset.synthetic is True and loaded.dataset.validated_by is None
    assert {q.category for q in loaded.dataset.questions} == set(Category)
    assert "SYNTHETIC" in loaded.dataset.description


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"id": "has space"}, "questions[1].id"),
        ({"id": "q-1"}, "duplicate of questions[0]"),
    ],
)
def test_question_ids_must_be_well_formed_and_unique(change: dict[str, Any], expected: str) -> None:
    found = problems(dataset(question(), question("q-2") | change))
    assert any(expected in p for p in found), found


def test_invalid_uuids_grades_and_missing_fields_are_reported_by_location() -> None:
    bad = question(relevant_chunks=[{"chunk_id": "not-a-uuid", "document_id": str(DOC_A), "grade": 4}])
    del bad["category"]
    found = problems(dataset(bad))
    assert any(p.startswith("questions[0].category") for p in found)
    assert any(p.startswith("questions[0].relevant_chunks[0].chunk_id") for p in found)
    assert any(p.startswith("questions[0].relevant_chunks[0].grade") for p in found)


@pytest.mark.parametrize("grade", [True, 1.0, "2", -1, 4])
def test_grades_are_strict_integers_from_0_to_3(grade: Any) -> None:
    assert problems(dataset(question(relevant_chunks=[label(3), label(grade)])))


def test_unknown_fields_and_categories_are_refused() -> None:
    assert any("questions[0].colour" in p for p in problems(dataset(question(colour="red"))))
    assert any("questions[0].category" in p for p in problems(dataset(question(category="opinion"))))
    assert any("extra" in p for p in problems(dataset(extra=1)))


def test_answerability_must_match_the_category() -> None:
    assert any(
        "answerable" in p for p in problems(dataset(question(category="unanswerable", relevant_chunks=[])))
    )
    assert any("answerable" in p for p in problems(dataset(question(answerable=False))))


def test_gold_chunks_and_documents_cannot_repeat() -> None:
    first = label(3)
    found = problems(
        dataset(
            question(
                relevant_chunks=[first, first | {"grade": 1}],
                relevant_documents=[{"document_id": str(DOC_A), "grade": 1}] * 2,
            )
        )
    )
    assert any("relevant_chunks[1].chunk_id: duplicate" in p for p in found)
    assert any("relevant_documents[1].document_id: duplicate" in p for p in found)


def test_an_answerable_question_needs_a_positively_graded_chunk() -> None:
    assert any("at least one chunk graded 1-3" in p for p in problems(dataset(question(relevant_chunks=[]))))
    assert problems(dataset(question(relevant_chunks=[label(0)])))


def test_unanswerable_questions_may_only_carry_grade_zero_labels() -> None:
    def unanswerable(**override: Any) -> dict[str, Any]:
        return question(category="unanswerable", answerable=False, relevant_chunks=[]) | override

    parse_dataset(dataset(unanswerable()))
    parse_dataset(dataset(unanswerable(relevant_chunks=[label(0)])))
    assert problems(dataset(unanswerable(relevant_chunks=[label(1)])))
    assert problems(dataset(unanswerable(relevant_documents=[{"document_id": str(DOC_A), "grade": 2}])))


def test_multi_document_questions_need_relevant_chunks_from_two_documents() -> None:
    same = question(category="multi_document", relevant_chunks=[label(3), label(2)])
    assert any("2+ documents" in p for p in problems(dataset(same)))
    # A grade-0 chunk from another document does not count.
    zero = question(category="multi_document", relevant_chunks=[label(3), label(0, DOC_B)])
    assert any("2+ documents" in p for p in problems(dataset(zero)))


@pytest.mark.parametrize(
    "query",
    [
        "",
        "   \t ",
        "كم تستغرق جلسة التدريب؟",  # Arabic: the platform is English-only
        "コーチングセッションの長さは",
        "x" * 2001,
    ],
)
def test_queries_must_be_english_and_within_the_query_limit(query: str) -> None:
    assert any("questions[0].query" in p for p in problems(dataset(question(query=query))))


def test_dataset_level_rules() -> None:
    assert any("language" in p for p in problems(dataset(language="ar")))
    assert any("schema_version" in p for p in problems(dataset(schema_version="2")))
    assert any("dataset_version" in p for p in problems(dataset(dataset_version="v 1")))
    assert any("questions" in p for p in problems(dataset(questions=[])))
    assert any("validated_by" in p for p in problems(dataset(synthetic=False)))
    parse_dataset(dataset(synthetic=False, validated_by="Content owner", validated_at="2026-12-01"))


def test_every_problem_is_reported_at_once_and_none_echoes_query_text() -> None:
    secret_query = "كلمة سرية جدا"
    with pytest.raises(DatasetError) as caught:
        parse_dataset(dataset(question(query=secret_query, id="bad id", answerable="yes")))
    message = str(caught.value) + " ".join(str(i) for i in caught.value.issues)
    assert secret_query not in message
    # Pydantic stops at the type error; the cross-field rules run on a schema-valid dataset.
    found = problems(dataset(question(query=secret_query, id="bad id")))
    assert len(found) >= 2 and all(secret_query not in p for p in found)


def test_the_checksum_ignores_key_order_and_whitespace_but_not_content(tmp_path: Path) -> None:
    data = dataset(question(), question("q-2"))
    reordered = json.loads(json.dumps(data, sort_keys=True))
    assert canonical_checksum(data) == canonical_checksum(reordered)
    (tmp_path / "a.json").write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "b.json").write_text(json.dumps(reordered, indent=4), encoding="utf-8")
    assert load_dataset(tmp_path / "a.json").checksum == load_dataset(tmp_path / "b.json").checksum
    changed = copy.deepcopy(data)
    changed["questions"][0]["relevant_chunks"][0]["grade"] = 2
    assert canonical_checksum(changed) != canonical_checksum(data)


def test_load_refuses_duplicate_keys_bad_encoding_bad_json_and_huge_files(tmp_path: Path) -> None:
    path = tmp_path / "d.json"
    path.write_text('{"schema_version": "1", "schema_version": "1"}', encoding="utf-8")
    with pytest.raises(DatasetError, match="duplicate key"):
        load_dataset(path)
    path.write_bytes(b"\xff\xfe{}")
    with pytest.raises(DatasetError, match="UTF-8"):
        load_dataset(path)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(DatasetError, match="not valid JSON"):
        load_dataset(path)
    path.write_bytes(b" " * (MAX_DATASET_BYTES + 1))
    with pytest.raises(DatasetError, match="larger than"):
        load_dataset(path)
    path.write_text("\ufeff" + json.dumps(dataset()), encoding="utf-8")  # a BOM is accepted
    assert load_dataset(path).dataset.dataset_version == "unit-v1"
