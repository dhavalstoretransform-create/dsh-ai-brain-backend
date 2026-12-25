"""Stage 3.8.6 Phase H review manifests: schema, cross-file rules, conversations, versioning (pure)."""

import copy
import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.modules.evaluation.dataset import DatasetError, canonical_checksum, load_dataset
from app.modules.evaluation.review import (
    load_draft_dataset,
    load_review,
    normalized_question,
    parse_draft_dataset,
    parse_review,
    quote_in_text,
    review_summary,
    serialize,
    write_new_version,
)

DOC_A, DOC_B, DOC_X = (str(uuid.uuid4()) for _ in range(3))
VER_A, VER_B = str(uuid.uuid4()), str(uuid.uuid4())
C = [str(uuid.uuid4()) for _ in range(8)]


def label(chunk: str, grade: int = 3, document: str = DOC_A) -> dict[str, Any]:
    return {"chunk_id": chunk, "document_id": document, "grade": grade}


def dq(qid: str, query: str, category: str = "factual", labels: list | None = None, answerable: bool = True):
    return {
        "id": qid,
        "query": query,
        "category": category,
        "answerable": answerable,
        "relevant_chunks": labels if labels is not None else [label(C[0])],
    }


def rq(qid: str, category: str = "direct_fact", answerability: str = "answerable", **override: Any):
    entry: dict[str, Any] = {
        "id": qid,
        "review_category": category,
        "answerability": answerability,
        "expected_answer": "An answer taken from the evidence.",
        "evidence": [{"chunk_id": C[0], "document_id": DOC_A, "quote": "the quote"}],
    }
    entry.update(override)
    return entry


def base_dataset() -> dict[str, Any]:
    return {
        "schema_version": "1",
        "dataset_version": "0.1-draft",
        "language": "en",
        "synthetic": False,
        "description": "unit draft",
        "validated_by": None,
        "validated_at": None,
        "questions": [
            dq("q-direct", "What is the Two Question Test?"),
            dq(
                "q-multi",
                "What does the Lindsay Clancy episode examine?",
                "topic",
                [label(C[1]), label(C[2], 2)],
            ),
            dq(
                "q-cross",
                "What are her credentials and life story episodes?",
                "multi_document",
                [label(C[3], 3, DOC_B), label(C[4], 2)],
            ),
            dq(
                "q-none",
                "What is the wheel torque for a car?",
                "unanswerable",
                [label(C[5], 0)],
                answerable=False,
            ),
            dq(
                "q-part",
                "When was the TikTok episode published and how many downloads?",
                "episode",
                [label(C[6])],
            ),
            dq("q-amb", "What does she say about avoidants?", "topic", [label(C[1], 2), label(C[7], 2)]),
            dq("q-c1", "Which episode covers the TikTok ban?", "episode", [label(C[6])]),
            dq("q-c2", "When was it published?", "episode", [label(C[6])]),
        ],
    }


def base_manifest(dataset: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "dataset_version": dataset["dataset_version"],
        "dataset_checksum": canonical_checksum(dataset),
        "created_at": "2026-12-25T10:00:00Z",
        "description": "unit manifest",
        "sources": [
            {"document_id": DOC_A, "version_id": VER_A, "slug": "catalog"},
            {"document_id": DOC_B, "version_id": VER_B, "slug": "voice"},
        ],
        "questions": [
            rq("q-direct"),
            rq(
                "q-multi",
                "multi_passage",
                evidence=[
                    {"chunk_id": C[1], "document_id": DOC_A, "quote": "one"},
                    {"chunk_id": C[2], "document_id": DOC_A, "quote": "two"},
                ],
            ),
            rq(
                "q-cross",
                "cross_document",
                evidence=[
                    {"chunk_id": C[3], "document_id": DOC_B, "quote": "voice"},
                    {"chunk_id": C[4], "document_id": DOC_A, "quote": "catalog"},
                ],
            ),
            rq(
                "q-none",
                "unanswerable",
                "unanswerable",
                expected_answer=None,
                evidence=[],
                unavailable_reason="Neither document discusses cars.",
            ),
            rq(
                "q-part",
                "partial",
                "partial",
                evidence=[{"chunk_id": C[6], "document_id": DOC_A, "quote": "date"}],
                supported_parts=["publication date"],
                unsupported_parts=["download numbers"],
                unavailable_reason="No audience statistics in either document.",
            ),
            rq(
                "q-amb",
                "ambiguous",
                "ambiguous",
                evidence=[
                    {"chunk_id": C[1], "document_id": DOC_A, "quote": "fearful"},
                    {"chunk_id": C[7], "document_id": DOC_A, "quote": "dismissive"},
                ],
                ambiguity={
                    "interpretations": ["fearful avoidant", "dismissive avoidant"],
                    "clarification": "Which avoidant style?",
                },
            ),
            rq(
                "q-c1",
                evidence=[{"chunk_id": C[6], "document_id": DOC_A, "quote": "ban"}],
                conversation={"id": "conv-1", "turn": 1},
            ),
            rq(
                "q-c2",
                "follow_up",
                evidence=[{"chunk_id": C[6], "document_id": DOC_A, "quote": "28 Jan 2025"}],
                conversation={
                    "id": "conv-1",
                    "turn": 2,
                    "depends_on": "q-c1",
                    "standalone_rewrite": "When was the TikTok ban episode published?",
                },
            ),
        ],
        "history": [{"dataset_version": "0.1-draft", "date": "2026-12-25", "summary": "First draft."}],
    }


def issues_of(manifest: dict[str, Any], dataset: dict[str, Any] | None = None) -> list[str]:
    loaded = parse_draft_dataset(dataset or base_dataset())
    with pytest.raises(DatasetError) as caught:
        parse_review(manifest, loaded)
    return [str(i) for i in caught.value.issues]


def entry(manifest: dict[str, Any], qid: str) -> dict[str, Any]:
    return next(q for q in manifest["questions"] if q["id"] == qid)


# --- a valid draft ------------------------------------------------------------------------------


def test_a_consistent_draft_dataset_and_manifest_are_accepted() -> None:
    data = base_dataset()
    loaded = parse_draft_dataset(data)
    review = parse_review(base_manifest(data), loaded)
    summary = review_summary(review.manifest)
    assert summary["questions"] == 8
    assert summary["by_review_status"] == {"draft": 8}
    assert summary["by_validation_status"] == {"pending": 8}
    assert summary["conversations"] == 1 and summary["approved"] == 0
    assert summary["by_answerability"] == {"ambiguous": 1, "answerable": 5, "partial": 1, "unanswerable": 1}


def test_statuses_default_to_draft_and_pending() -> None:
    data = base_dataset()
    review = parse_review(base_manifest(data), parse_draft_dataset(data))
    assert {(q.review_status.value, q.validation_status.value) for q in review.manifest.questions} == {
        ("draft", "pending")
    }


def test_the_runner_still_refuses_an_unvalidated_draft(tmp_path: Path) -> None:
    path = tmp_path / "draft.json"
    path.write_text(json.dumps(base_dataset()), encoding="utf-8")
    with pytest.raises(DatasetError) as caught:
        load_dataset(path)
    assert [i.location for i in caught.value.issues] == ["validated_by"]
    assert load_draft_dataset(path).dataset.dataset_version == "0.1-draft"


def test_a_draft_dataset_still_gets_every_other_dataset_rule() -> None:
    data = base_dataset()
    data["questions"][0]["relevant_chunks"] = []
    data["language"] = "fr"
    with pytest.raises(DatasetError) as caught:
        parse_draft_dataset(data)
    locations = {i.location for i in caught.value.issues}
    assert "language" in locations and "questions[0].relevant_chunks" in locations


# --- dataset binding and versioning -------------------------------------------------------------


def test_a_manifest_for_a_changed_dataset_is_stale() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    data["questions"][0]["relevant_chunks"][0]["grade"] = 2  # a label changed after review
    assert any("stale manifest" in p for p in issues_of(manifest, data))


def test_a_changed_question_text_makes_the_manifest_stale() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    data["questions"][0]["query"] = "What is the Three Question Test?"
    assert any("stale manifest" in p for p in issues_of(manifest, data))


def test_the_manifest_version_must_match_the_dataset() -> None:
    data = base_dataset()
    manifest = base_manifest(data) | {"dataset_version": "0.2-draft"}
    found = issues_of(manifest, data)
    assert any(p.startswith("dataset_version") for p in found)
    assert any(p.startswith("history") for p in found)


def test_history_must_end_with_the_current_version_and_not_repeat() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    manifest["history"] = [
        {"dataset_version": "0.1-draft", "date": "d", "summary": "s"},
        {"dataset_version": "0.1-draft", "date": "d", "summary": "s"},
    ]
    assert any("appears twice" in p for p in issues_of(manifest, data))
    manifest["history"] = [{"dataset_version": "0.0", "date": "d", "summary": "s"}]
    assert any("current dataset version" in p for p in issues_of(manifest, data))


def test_the_checksum_is_deterministic_and_ignores_key_order() -> None:
    data = base_dataset()
    reordered = json.loads(json.dumps(data, sort_keys=True))
    reordered = {k: reordered[k] for k in reversed(list(reordered))}
    assert canonical_checksum(data) == canonical_checksum(reordered)
    assert serialize(data) == serialize(reordered)
    changed = copy.deepcopy(data)
    changed["questions"][1]["relevant_chunks"][1]["grade"] = 1
    assert canonical_checksum(changed) != canonical_checksum(data)


def test_write_new_version_never_replaces_an_existing_version(tmp_path: Path) -> None:
    first = write_new_version(tmp_path / "datasets" / "v0.1.json", {"a": 1})
    original = first.read_bytes()
    with pytest.raises(FileExistsError):
        write_new_version(first, {"a": 2})
    assert first.read_bytes() == original
    second = write_new_version(tmp_path / "datasets" / "v0.2.json", {"a": 2})
    assert second.read_text(encoding="utf-8") == serialize({"a": 2}) and first.read_bytes() == original


def test_load_review_reads_files_and_rejects_bad_json(tmp_path: Path) -> None:
    data = base_dataset()
    dpath, mpath = tmp_path / "d.json", tmp_path / "m.json"
    write_new_version(dpath, data)
    write_new_version(mpath, base_manifest(data))
    loaded = load_draft_dataset(dpath)
    assert load_review(mpath, loaded).manifest.dataset_version == "0.1-draft"
    bad = tmp_path / "bad.json"
    bad.write_text('{"schema_version": "1", "schema_version": "1"}', encoding="utf-8")
    with pytest.raises(DatasetError, match="duplicate key"):
        load_review(bad, loaded)


# --- question ids and duplicates ----------------------------------------------------------------


def test_every_dataset_question_needs_exactly_one_review_entry() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    manifest["questions"].pop(0)
    assert any("have no review entry" in p for p in issues_of(manifest, data))
    manifest = base_manifest(data)
    manifest["questions"].append(copy.deepcopy(manifest["questions"][0]))
    assert any("duplicate of questions[0]" in p for p in issues_of(manifest, data))
    manifest = base_manifest(data)
    manifest["questions"].append(rq("q-ghost"))
    assert any("not a question of the dataset" in p for p in issues_of(manifest, data))


def test_duplicate_questions_differing_only_in_case_and_punctuation_are_refused() -> None:
    data = base_dataset()
    data["questions"].append(dq("q-dup", "what is the two-question test"))
    manifest = base_manifest(data)
    manifest["questions"].append(rq("q-dup"))
    assert any("same question as q-direct" in p for p in issues_of(manifest, data))


def test_near_duplicates_are_warnings_not_errors() -> None:
    data = base_dataset()
    data["questions"].append(dq("q-near", "What exactly is the Two Question Test?"))
    manifest = base_manifest(data)
    manifest["questions"].append(rq("q-near"))
    review = parse_review(manifest, parse_draft_dataset(data))
    assert [str(w) for w in review.warnings] == ["q-near: near-duplicate of q-direct"]


def test_normalized_question_removes_case_punctuation_and_spacing() -> None:
    assert normalized_question("  What's the TWO-question   test? ") == "what s the two question test"


# --- answerability ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("qid", "wrong"),
    [
        ("q-direct", "partial"),
        ("q-none", "answerable"),
        ("q-part", "answerable"),
        ("q-amb", "answerable"),
        ("q-c2", "ambiguous"),
    ],
)
def test_answerability_must_match_the_review_category(qid: str, wrong: str) -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, qid)["answerability"] = wrong
    assert any(".answerability: must be" in p for p in issues_of(manifest, data))


def test_an_invalid_answerability_value_is_refused() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["answerability"] = "maybe"
    assert any("answerability" in p for p in issues_of(manifest, data))


def test_answerability_must_agree_with_the_dataset() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(
        review_category="unanswerable",
        answerability="unanswerable",
        expected_answer=None,
        evidence=[],
        unavailable_reason="x",
    )
    assert any("disagrees with the dataset" in p for p in issues_of(manifest, data))


def test_an_unanswerable_question_cannot_cite_evidence_or_carry_an_answer() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-none").update(
        expected_answer="Invented.",
        unavailable_reason=None,
        evidence=[{"chunk_id": C[5], "document_id": DOC_A, "quote": "x"}],
    )
    found = issues_of(manifest, data)
    assert any("cannot cite evidence" in p for p in found)
    assert any("must be null" in p for p in found)
    assert any("unavailable_reason: required" in p for p in found)


def test_an_answerable_question_needs_an_answer_and_evidence() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(expected_answer=" ", evidence=[])
    found = issues_of(manifest, data)
    assert any("expected_answer: required" in p for p in found)
    assert any("at least one evidence quote" in p for p in found)


def test_a_partial_question_states_what_can_and_cannot_be_answered() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-part").update(unsupported_parts=[], unavailable_reason=None)
    found = issues_of(manifest, data)
    assert any("can and cannot be answered" in p for p in found)
    assert any("why the rest" in p for p in found)


def test_only_partial_questions_list_parts() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["supported_parts"] = ["x"]
    assert any("only for a partial question" in p for p in issues_of(manifest, data))


def test_an_ambiguous_question_needs_two_interpretations_and_a_clarification() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-amb")["ambiguity"] = {"interpretations": ["one"], "clarification": "Which?"}
    assert any("2+ interpretations" in p for p in issues_of(manifest, data))
    entry(manifest, "q-amb")["ambiguity"] = None
    assert any("2+ interpretations" in p for p in issues_of(manifest, data))
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["ambiguity"] = {"interpretations": ["a", "b"], "clarification": "c"}
    assert any("only for an ambiguous question" in p for p in issues_of(manifest, data))


# --- evidence -----------------------------------------------------------------------------------


def test_evidence_must_cite_a_chunk_labelled_relevant_in_the_dataset() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["evidence"][0]["chunk_id"] = C[7]  # not labelled for this question
    assert any("not a chunk graded 1-3" in p for p in issues_of(manifest, data))


def test_evidence_cannot_cite_a_grade_zero_chunk() -> None:
    data = base_dataset()
    data["questions"][0]["relevant_chunks"].append(label(C[5], 0))
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["evidence"].append({"chunk_id": C[5], "document_id": DOC_A, "quote": "x"})
    assert any("not a chunk graded 1-3" in p for p in issues_of(manifest, data))


def test_evidence_must_name_the_chunks_own_document() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["evidence"][0]["document_id"] = DOC_B
    assert any("differs from the dataset label" in p for p in issues_of(manifest, data))


def test_every_chunk_graded_two_or_three_needs_evidence() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-multi")["evidence"].pop()
    found = issues_of(manifest, data)
    assert any("graded 2-3 needs an evidence quote" in p for p in found)
    assert any("2+ chunks" in p for p in found)


def test_a_cross_document_question_needs_evidence_from_two_documents() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-cross")["evidence"] = [{"chunk_id": C[4], "document_id": DOC_A, "quote": "catalog"}]
    found = issues_of(manifest, data)
    assert any("from 2 documents" in p for p in found)


def test_a_cross_document_question_must_be_multi_document_in_the_dataset() -> None:
    data = base_dataset()
    data["questions"][2]["category"] = "topic"
    manifest = base_manifest(data)
    assert any("must be 'multi_document'" in p for p in issues_of(manifest, data))


def test_an_unlisted_document_is_refused() -> None:
    data = base_dataset()
    data["questions"][0]["relevant_chunks"] = [label(C[0], 3, DOC_X)]
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["evidence"][0]["document_id"] = DOC_X
    found = issues_of(manifest, data)
    assert any("not listed in sources" in p for p in found)


def test_an_overlong_or_empty_quote_is_refused() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["evidence"][0]["quote"] = ""
    assert issues_of(manifest, data)
    entry(manifest, "q-direct")["evidence"][0]["quote"] = "x" * 1001
    assert issues_of(manifest, data)


def test_quote_in_text_ignores_only_whitespace_differences() -> None:
    text = "Published: 28 Jan 2025\nEpisode 37:   The TikTok Ban"
    assert quote_in_text("28 Jan 2025 Episode 37: The TikTok Ban", text)
    assert not quote_in_text("28 Jan 2026", text)
    assert not quote_in_text("the tiktok ban", text)  # case matters
    assert not quote_in_text("   ", text)


def test_unknown_fields_are_refused() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["approved_by_owner"] = True
    assert any("approved_by_owner" in p for p in issues_of(manifest, data))


# --- conversations ------------------------------------------------------------------------------


def test_a_follow_up_needs_a_later_turn() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-c2")["conversation"] = None
    assert any("needs a conversation turn 2 or later" in p for p in issues_of(manifest, data))


def test_a_follow_up_must_depend_on_the_previous_turn_of_its_conversation() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-c2")["conversation"]["depends_on"] = "q-direct"
    assert any("previous turn of the same conversation" in p for p in issues_of(manifest, data))
    entry(manifest, "q-c2")["conversation"]["depends_on"] = "q-missing"
    assert any("must name a question" in p for p in issues_of(manifest, data))


def test_a_follow_up_needs_a_standalone_rewrite() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-c2")["conversation"]["standalone_rewrite"] = None
    assert any("standalone_rewrite: required" in p for p in issues_of(manifest, data))


def test_a_first_turn_depends_on_nothing() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-c1")["conversation"]["depends_on"] = "q-c2"
    assert any("the first turn depends on nothing" in p for p in issues_of(manifest, data))


def test_conversation_turns_must_be_contiguous_and_complete() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-c2")["conversation"]["turn"] = 3
    found = issues_of(manifest, data)
    assert any("without gaps or repeats" in p for p in found)
    manifest = base_manifest(data)
    entry(manifest, "q-c2")["conversation"] = None
    entry(manifest, "q-c2")["review_category"] = "direct_fact"
    assert any("without gaps or repeats" in p for p in issues_of(manifest, data))  # a one-turn conversation


def test_a_later_turn_must_be_marked_follow_up() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-c2")["review_category"] = "direct_fact"
    assert any("must be 'follow_up'" in p for p in issues_of(manifest, data))


def test_a_repeated_turn_is_refused() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-c2")["conversation"] = {"id": "conv-1", "turn": 1}
    entry(manifest, "q-c2")["review_category"] = "direct_fact"
    assert any("without gaps or repeats" in p for p in issues_of(manifest, data))


# --- review and validation status ---------------------------------------------------------------


def test_nothing_can_be_approved_while_the_dataset_has_no_validated_by() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(review_status="approved", validation_status="validated")
    assert any("nothing can be approved" in p for p in issues_of(manifest, data))


def test_approved_and_validated_go_together() -> None:
    data = base_dataset() | {"validated_by": "Reviewer (technical validation, not owner)"}
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(review_status="approved")
    assert any("must be validated" in p for p in issues_of(manifest, data))
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(validation_status="validated")
    assert any("must be approved" in p for p in issues_of(manifest, data))
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(
        review_status="approved",
        validation_status="validated",
        reviewed_by="Reviewer",
        reviewed_at="2026-12-26T10:00:00+00:00",
    )
    review = parse_review(manifest, parse_draft_dataset(data))
    assert review_summary(review.manifest)["approved"] == 1


def test_a_status_other_than_draft_names_who_reviewed_it_and_when() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(review_status="reviewed")
    assert any("needs reviewed_by and reviewed_at" in p for p in issues_of(manifest, data))
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(review_status="reviewed", reviewed_by="Reviewer")
    assert any("needs reviewed_by and reviewed_at" in p for p in issues_of(manifest, data))
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(
        review_status="reviewed", reviewed_by="Reviewer", reviewed_at="2026-12-26T10:00:00+00:00"
    )
    assert parse_review(manifest, parse_draft_dataset(data)).manifest.questions[0].reviewed_by == "Reviewer"


def test_a_draft_question_has_no_reviewer() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(reviewed_by="Reviewer", reviewed_at="2026-12-26T10:00:00+00:00")
    assert any("draft question has no reviewer" in p for p in issues_of(manifest, data))


def test_an_unknown_status_is_refused() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct")["review_status"] = "auto_approved"
    assert any("review_status" in p for p in issues_of(manifest, data))


def test_messages_never_echo_question_text_or_quotes() -> None:
    data = base_dataset()
    manifest = base_manifest(data)
    entry(manifest, "q-direct").update(
        expected_answer=None, evidence=[{"chunk_id": C[7], "document_id": DOC_B, "quote": "SECRET QUOTE"}]
    )
    data["questions"].append(dq("q-dup", "WHAT is the two question test"))
    manifest["questions"].append(rq("q-dup"))
    manifest["dataset_checksum"] = canonical_checksum(data)
    text = " ".join(issues_of(manifest, data))
    assert "SECRET QUOTE" not in text and "two question" not in text.lower()
