"""Stage 3.8.6 Phase H human review decisions: recording rules and applying them to a next version (pure)."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from app.modules.evaluation.dataset import DatasetError, canonical_checksum
from app.modules.evaluation.decisions import (
    Decision,
    apply_decisions,
    decision_summary,
    load_decisions,
    parse_decisions,
    release_plan,
    reviewer_name_problem,
    template,
)
from app.modules.evaluation.review import parse_draft_dataset, parse_review
from tests.unit.test_evaluation_review import C, base_dataset, base_manifest, entry, label

WHEN = "2026-12-26T10:00:00+00:00"
REVIEWER = {"name": "Pat Reviewer", "role": "technical validation, not owner", "identity_confirmed": True}


def decisions_for(dataset: dict[str, Any], *entries: dict[str, Any], reviewer: Any = REVIEWER) -> dict:
    data = template(parse_draft_dataset(dataset))
    data["reviewer"] = reviewer
    by_id = {e["question_id"]: e for e in entries}
    data["decisions"] = [by_id.get(d["question_id"], d) for d in data["decisions"]]
    return data


def problems(data: dict[str, Any], dataset: dict[str, Any]) -> list[str]:
    with pytest.raises(DatasetError) as caught:
        parse_decisions(data, parse_draft_dataset(dataset))
    return [str(i) for i in caught.value.issues]


def accept(qid: str) -> dict[str, Any]:
    return {"question_id": qid, "decision": "accept", "decided_at": WHEN}


def correct(qid: str, text: str = "Add the overlapping chunk as grade 2.") -> dict[str, Any]:
    return {"question_id": qid, "decision": "correct", "decided_at": WHEN, "correction": text}


def remove(qid: str, notes: str = "Duplicates another question.") -> dict[str, Any]:
    return {"question_id": qid, "decision": "remove", "decided_at": WHEN, "notes": notes}


# --- recording decisions --------------------------------------------------------------------------


def test_the_template_leaves_every_question_pending_and_names_no_reviewer() -> None:
    dataset = base_dataset()
    data = template(parse_draft_dataset(dataset))
    assert data["reviewer"] is None
    assert {d["decision"] for d in data["decisions"]} == {"pending"}
    loaded = parse_decisions(data, parse_draft_dataset(dataset))
    assert decision_summary(loaded, parse_draft_dataset(dataset)) == {
        "pending": 8,
        "accept": 0,
        "correct": 0,
        "remove": 0,
    }


def test_a_complete_set_of_human_decisions_is_accepted() -> None:
    dataset = base_dataset()
    data = decisions_for(dataset, accept("q-direct"), correct("q-multi"), remove("q-amb"))
    loaded = parse_decisions(data, parse_draft_dataset(dataset))
    assert loaded.decision_for("q-direct") is Decision.ACCEPT
    assert loaded.decision_for("q-multi") is Decision.CORRECT
    assert loaded.decision_for("q-amb") is Decision.REMOVE
    assert decision_summary(loaded, parse_draft_dataset(dataset))["pending"] == 5


def test_a_question_without_an_entry_is_pending_not_approved() -> None:
    dataset = base_dataset()
    data = decisions_for(dataset, accept("q-direct"))
    data["decisions"] = [d for d in data["decisions"] if d["question_id"] != "q-none"]
    loaded = parse_decisions(data, parse_draft_dataset(dataset))
    assert loaded.decision_for("q-none") is Decision.PENDING


def test_any_decision_needs_a_confirmed_reviewer() -> None:
    dataset = base_dataset()
    assert any(
        "reviewer" in p for p in problems(decisions_for(dataset, accept("q-direct"), reviewer=None), dataset)
    )
    unconfirmed = REVIEWER | {"identity_confirmed": False}
    found = problems(decisions_for(dataset, accept("q-direct"), reviewer=unconfirmed), dataset)
    assert any("confirm their identity" in p for p in found)
    blank = REVIEWER | {"name": "   "}
    assert any(
        "reviewer.name" in p
        for p in problems(decisions_for(dataset, accept("q-direct"), reviewer=blank), dataset)
    )


@pytest.mark.parametrize("name", ["Claude", "Claude Opus", "AI reviewer", "automated check", "review script"])
def test_the_generating_system_cannot_be_the_reviewer(name: str) -> None:
    dataset = base_dataset()
    found = problems(decisions_for(dataset, accept("q-direct"), reviewer=REVIEWER | {"name": name}), dataset)
    assert any("not a model, assistant or automated system" in p for p in found)
    assert reviewer_name_problem(name) is not None


def test_ordinary_human_names_are_accepted() -> None:
    for name in ["Pat Reviewer", "Dhaval S.", "Maria Aiello", "Sam Botha"]:
        assert reviewer_name_problem(name) is None


def test_a_decision_needs_a_timezone_aware_time() -> None:
    dataset = base_dataset()
    for bad in [None, "yesterday", "2026-12-26T10:00:00"]:
        found = problems(decisions_for(dataset, accept("q-direct") | {"decided_at": bad}), dataset)
        assert any("decided_at" in p for p in found)


def test_a_correction_states_what_to_change_and_only_corrections_do() -> None:
    dataset = base_dataset()
    assert any("correction" in p for p in problems(decisions_for(dataset, correct("q-direct", " ")), dataset))
    found = problems(decisions_for(dataset, accept("q-direct") | {"correction": "x"}), dataset)
    assert any("only for a 'correct' decision" in p for p in found)


def test_a_removal_states_why() -> None:
    dataset = base_dataset()
    assert any(
        "why the question is removed" in p
        for p in problems(decisions_for(dataset, remove("q-amb", "")), dataset)
    )


def test_a_pending_entry_carries_no_time_or_correction() -> None:
    dataset = base_dataset()
    pending = {"question_id": "q-direct", "decision": "pending", "decided_at": WHEN}
    assert any("pending decision" in p for p in problems(decisions_for(dataset, pending), dataset))


def test_decisions_are_bound_to_one_dataset_version() -> None:
    dataset = base_dataset()
    data = decisions_for(dataset, accept("q-direct"))
    changed = copy.deepcopy(dataset)
    changed["questions"][0]["relevant_chunks"].append(label(C[7], 1))
    assert any("wrong version" in p for p in problems(data, changed))
    data = decisions_for(dataset, accept("q-direct")) | {"dataset_version": "0.2-draft"}
    assert any("dataset_version" in p for p in problems(data, dataset))


def test_unknown_and_duplicate_question_ids_are_refused() -> None:
    dataset = base_dataset()
    data = decisions_for(dataset, accept("q-direct"))
    data["decisions"].append(accept("q-direct"))
    data["decisions"].append(accept("q-ghost"))
    found = problems(data, dataset)
    assert any("duplicate" in p for p in found)
    assert any("not a question of the dataset" in p for p in found)


def test_unknown_fields_and_decisions_are_refused() -> None:
    dataset = base_dataset()
    data = decisions_for(dataset, accept("q-direct") | {"decision": "auto_approve"})
    assert any("decision" in p for p in problems(data, dataset))
    data = decisions_for(dataset) | {"approved": True}
    assert any("approved" in p for p in problems(data, dataset))


def test_load_decisions_reads_a_file(tmp_path: Path) -> None:
    dataset = base_dataset()
    path = tmp_path / "d.json"
    path.write_text(json.dumps(decisions_for(dataset, accept("q-direct"))), encoding="utf-8")
    assert load_decisions(path, parse_draft_dataset(dataset)).decision_for("q-direct") is Decision.ACCEPT


def test_messages_never_echo_the_reviewer_name_or_correction_text() -> None:
    dataset = base_dataset()
    data = decisions_for(
        dataset,
        correct("q-direct", "SECRET CORRECTION") | {"decided_at": "bad"},
        reviewer=REVIEWER | {"name": "Claude Secret", "identity_confirmed": False},
    )
    text = " ".join(problems(data, dataset))
    assert "SECRET" not in text and "Claude" not in text


# --- applying decisions to a next version ---------------------------------------------------------


def next_version(dataset: dict[str, Any], manifest: dict[str, Any]) -> tuple[dict, dict]:
    new_d, new_m = copy.deepcopy(dataset), copy.deepcopy(manifest)
    new_d["dataset_version"] = new_m["dataset_version"] = "0.2-draft"
    return new_d, new_m


def mark_accepted(manifest: dict[str, Any], qid: str) -> None:
    entry(manifest, qid).update(review_status="reviewed", reviewed_by=REVIEWER["name"], reviewed_at=WHEN)


def applied(decided: list[dict[str, Any]], edit) -> tuple[list[str], list[dict[str, Any]]]:
    dataset = base_dataset()
    manifest = base_manifest(dataset)
    loaded = parse_decisions(decisions_for(dataset, *decided), parse_draft_dataset(dataset))
    new_d, new_m = next_version(dataset, manifest)
    edit(new_d, new_m)
    issues, records = apply_decisions(dataset, manifest, loaded, new_d, new_m)
    return [str(i) for i in issues], records


def test_a_next_version_that_follows_the_decisions_is_accepted() -> None:
    def edit(d: dict, m: dict) -> None:
        mark_accepted(m, "q-direct")
        entry(m, "q-multi")["expected_answer"] = "A corrected answer taken from the evidence."
        d["questions"] = [q for q in d["questions"] if q["id"] != "q-amb"]
        m["questions"] = [q for q in m["questions"] if q["id"] != "q-amb"]

    issues, records = applied([accept("q-direct"), correct("q-multi"), remove("q-amb")], edit)
    assert issues == []
    by_id = {r["question_id"]: r for r in records}
    assert by_id["q-multi"]["changed"] and by_id["q-multi"]["new"]["expected_answer"].startswith(
        "A corrected"
    )
    assert by_id["q-multi"]["original"]["expected_answer"] == "An answer taken from the evidence."
    assert by_id["q-multi"]["reason"] == "Add the overlapping chunk as grade 2."
    assert by_id["q-amb"]["decision"] == "remove" and by_id["q-amb"]["new"] is None
    assert by_id["q-direct"]["reviewer"] == REVIEWER["name"] and not by_id["q-direct"]["changed"]
    assert by_id["q-none"]["decision"] == "pending" and by_id["q-none"]["reviewer"] is None


def test_the_result_still_passes_the_manifest_rules() -> None:
    dataset = base_dataset()
    manifest = base_manifest(dataset)
    new_d, new_m = next_version(dataset, manifest)
    mark_accepted(new_m, "q-direct")
    new_m["dataset_checksum"] = canonical_checksum(new_d)
    new_m["history"].append(
        {"dataset_version": "0.2-draft", "date": "2026-12-26", "summary": "Review applied."}
    )
    parse_review(new_m, parse_draft_dataset(new_d))


def test_a_change_without_a_correct_decision_is_refused() -> None:
    def edit(d: dict, m: dict) -> None:
        d["questions"][0]["query"] = "A reworded question?"

    issues, _ = applied([], edit)
    assert any("changed without a 'correct' decision" in p for p in issues)
    issues, _ = applied([accept("q-direct")], lambda d, m: (edit(d, m), mark_accepted(m, "q-direct")))
    assert any("changed without a 'correct' decision" in p for p in issues)


def test_a_label_change_counts_as_a_change() -> None:
    def edit(d: dict, m: dict) -> None:
        d["questions"][0]["relevant_chunks"][0]["grade"] = 2

    issues, _ = applied([], edit)
    assert any("changed without" in p for p in issues)


def test_a_correction_that_was_not_applied_is_refused() -> None:
    issues, _ = applied([correct("q-multi")], lambda d, m: None)
    assert any("decided 'correct' but unchanged" in p for p in issues)


def test_removal_needs_a_remove_decision_and_a_remove_decision_needs_removal() -> None:
    def drop(d: dict, m: dict) -> None:
        d["questions"] = [q for q in d["questions"] if q["id"] != "q-amb"]
        m["questions"] = [q for q in m["questions"] if q["id"] != "q-amb"]

    issues, _ = applied([], drop)
    assert any("removed without a 'remove' decision" in p for p in issues)
    issues, _ = applied([remove("q-amb")], lambda d, m: None)
    assert any("decided 'remove' but still present" in p for p in issues)


def test_new_questions_cannot_be_slipped_in() -> None:
    def add(d: dict, m: dict) -> None:
        extra = copy.deepcopy(d["questions"][0]) | {"id": "q-new", "query": "A brand new question?"}
        d["questions"].append(extra)
        m["questions"].append(copy.deepcopy(entry(m, "q-direct")) | {"id": "q-new"})

    issues, _ = applied([], add)
    assert any("added without a decision" in p for p in issues)


def test_statuses_follow_the_decision_and_never_validate() -> None:
    issues, _ = applied([accept("q-direct")], lambda d, m: None)
    assert any("review_status must be 'reviewed'" in p for p in issues)
    issues, _ = applied([], lambda d, m: entry(m, "q-direct").update(review_status="reviewed"))
    assert any("review_status must be 'draft'" in p for p in issues)

    def validated(d: dict, m: dict) -> None:
        mark_accepted(m, "q-direct")
        entry(m, "q-direct")["validation_status"] = "validated"

    issues, _ = applied([accept("q-direct")], validated)
    assert any("never validates" in p for p in issues)


def test_corrected_questions_go_back_to_draft_for_a_fresh_review() -> None:
    def edit(d: dict, m: dict) -> None:
        entry(m, "q-multi").update(
            expected_answer="Corrected.",
            review_status="reviewed",
            reviewed_by=REVIEWER["name"],
            reviewed_at=WHEN,
        )

    issues, _ = applied([correct("q-multi")], edit)
    assert any("review_status must be 'draft'" in p for p in issues)


def test_reviewer_and_time_come_from_the_decision() -> None:
    def edit(d: dict, m: dict) -> None:
        entry(m, "q-direct").update(review_status="reviewed", reviewed_by="Someone Else", reviewed_at=WHEN)

    issues, _ = applied([accept("q-direct")], edit)
    assert any("must come from the decision" in p for p in issues)


def test_decisions_for_another_base_are_refused() -> None:
    dataset = base_dataset()
    manifest = base_manifest(dataset)
    loaded = parse_decisions(decisions_for(dataset, accept("q-direct")), parse_draft_dataset(dataset))
    other = copy.deepcopy(dataset)
    other["description"] = "another dataset"
    issues, records = apply_decisions(other, manifest, loaded, *next_version(other, manifest))
    assert records == [] and any("do not belong" in str(i) for i in issues)


# --- carrying reviews forward and releasing -------------------------------------------------------

EARLIER = "2026-12-25T11:29:00+05:30"


def reviewed_base() -> tuple[dict[str, Any], dict[str, Any]]:
    """A base version where q-direct was already reviewed in an earlier round."""
    dataset = base_dataset()
    manifest = base_manifest(dataset)
    entry(manifest, "q-direct").update(
        review_status="reviewed", reviewed_by="Pat Reviewer", reviewed_at=EARLIER
    )
    return dataset, manifest


def test_an_unchanged_reviewed_question_keeps_its_review_when_pending() -> None:
    dataset, manifest = reviewed_base()
    loaded = parse_decisions(decisions_for(dataset), parse_draft_dataset(dataset))
    new_d, new_m = next_version(dataset, manifest)
    issues, _ = apply_decisions(dataset, manifest, loaded, new_d, new_m)
    assert issues == []


def test_a_carried_review_cannot_be_dropped_or_reattributed() -> None:
    dataset, manifest = reviewed_base()
    loaded = parse_decisions(decisions_for(dataset), parse_draft_dataset(dataset))
    new_d, new_m = next_version(dataset, manifest)
    entry(new_m, "q-direct").update(review_status="draft", reviewed_by=None, reviewed_at=None)
    issues = [str(i) for i in apply_decisions(dataset, manifest, loaded, new_d, new_m)[0]]
    assert any("review_status must be 'reviewed'" in p for p in issues)
    new_d, new_m = next_version(dataset, manifest)
    entry(new_m, "q-direct")["reviewed_by"] = "Someone Else"
    issues = [str(i) for i in apply_decisions(dataset, manifest, loaded, new_d, new_m)[0]]
    assert any("keeps its recorded reviewer and time" in p for p in issues)


def test_a_changed_question_does_not_keep_an_old_review() -> None:
    dataset, manifest = reviewed_base()
    loaded = parse_decisions(decisions_for(dataset, correct("q-direct")), parse_draft_dataset(dataset))
    new_d, new_m = next_version(dataset, manifest)
    entry(new_m, "q-direct").update(
        expected_answer="Corrected.", review_status="draft", reviewed_by=None, reviewed_at=None
    )
    issues, _ = apply_decisions(dataset, manifest, loaded, new_d, new_m)
    assert issues == []


def test_release_plan_needs_a_review_for_every_question() -> None:
    dataset, manifest = reviewed_base()
    others = [accept(q["id"]) for q in dataset["questions"] if q["id"] != "q-direct"]
    loaded = parse_decisions(decisions_for(dataset, *others), parse_draft_dataset(dataset))
    issues, plan = release_plan(dataset, manifest, loaded)
    assert issues == [] and len(plan) == 8
    assert plan["q-direct"] == ("Pat Reviewer", EARLIER) and plan["q-multi"] == (REVIEWER["name"], WHEN)
    loaded = parse_decisions(decisions_for(dataset, *others[:-1]), parse_draft_dataset(dataset))
    issues, _ = release_plan(dataset, manifest, loaded)
    assert any("1 question(s) have no human review yet" in str(i) for i in issues)


def test_release_plan_refuses_outstanding_corrections_and_removals() -> None:
    dataset, manifest = reviewed_base()
    loaded = parse_decisions(
        decisions_for(dataset, correct("q-multi"), remove("q-amb")), parse_draft_dataset(dataset)
    )
    issues = [str(i) for i in release_plan(dataset, manifest, loaded)[0]]
    assert any("q-multi" in p and "new draft" in p for p in issues)
    assert any("q-amb" in p and "new draft" in p for p in issues)


def test_release_plan_needs_a_confirmed_reviewer_and_the_right_base() -> None:
    dataset, manifest = reviewed_base()
    loaded = parse_decisions(decisions_for(dataset, reviewer=None), parse_draft_dataset(dataset))
    assert any("confirmed human reviewer" in str(i) for i in release_plan(dataset, manifest, loaded)[0])
    other = copy.deepcopy(dataset) | {"description": "another"}
    loaded = parse_decisions(decisions_for(dataset, accept("q-multi")), parse_draft_dataset(dataset))
    assert any("do not belong" in str(i) for i in release_plan(other, manifest, loaded)[0])
