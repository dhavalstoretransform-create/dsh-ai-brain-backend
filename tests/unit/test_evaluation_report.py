"""Stage 3.8.6 reports, Markdown, regression comparison, thresholds and privacy (pure)."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.modules.evaluation.regression import (
    apply_thresholds,
    compare_reports,
    direction,
    flatten_metrics,
    load_thresholds,
)
from app.modules.evaluation.report import (
    QuestionResult,
    RetrievedRecord,
    build_report,
    render_comparison_markdown,
    render_markdown,
    write_run,
)
from app.modules.evaluation.runner import (
    EvaluationOptions,
    EvaluationPrerequisiteError,
    capture_configuration,
    ensure_local_database,
    validate_options,
)

K = (1, 3)
SECRET_QUERY = "What is the private salary of the coach?"


def record(rank: int, grade: int | None, score: float = 0.8, authorized: bool = True) -> RetrievedRecord:
    return RetrievedRecord(rank, f"c{rank}", "d1", score, grade, authorized)


def latency(total: float) -> dict[str, float]:
    return {
        "embedding_ms": total / 2,
        "qdrant_ms": 1.0,
        "retrieval_ms": total - 1,
        "context_ms": 1.0,
        "total_ms": total,
    }


def context(**extra: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "budget_compliant": True,
        "token_utilization": 0.5,
        "truncation_rate": 0.0,
        "duplicate_removal_rate": 0.0,
        "provenance_preserved": 1.0,
        "context_recall": 1.0,
        "context_recall_retrieved": 1.0,
        "context_precision": 0.5,
        "lost": {},
        "covered_via_duplicate": 0,
        "truncated_relevant": 0,
    } | extra


def results() -> list[QuestionResult]:
    return [
        QuestionResult(
            "a1",
            "factual",
            True,
            cold=True,
            retrieved=[record(1, 3, 0.9), record(2, None)],
            top_score=0.9,
            metrics={"reciprocal_rank": 1.0, "chunk_coverage": 1.0, "document_coverage": 1.0}
            | {f"{n}@{k}": 1.0 for k in K for n in ("precision", "recall", "hit_rate", "ndcg")}
            | {f"{n}@{k}": 1.0 for k in K for n in ("document_recall", "document_hit_rate")},
            context=context(),
            latency_ms=latency(100.0),
        ),
        QuestionResult(
            "a2",
            "factual",
            True,
            retrieved=[record(1, None, 0.7), record(2, 2, 0.6)],
            top_score=0.7,
            metrics={"reciprocal_rank": 0.5, "chunk_coverage": 0.5, "document_coverage": 1.0}
            | {f"{n}@{k}": 0.0 for k in K for n in ("precision", "recall", "hit_rate", "ndcg")}
            | {f"{n}@{k}": 0.5 for k in K for n in ("document_recall", "document_hit_rate")},
            context=context(context_recall=0.5, lost={"over_budget": 1}),
            latency_ms=latency(20.0),
        ),
        QuestionResult(
            "a3",
            "topic",
            True,
            label_status="stale",
            label_problems={"stale": 1},
            retrieved=[record(1, None)],
            top_score=0.8,
            context=context(),
            latency_ms=latency(30.0),
        ),
        QuestionResult("a4", "topic", True, outcome="failed", error_code="query_embedding_unavailable"),
        QuestionResult(
            "u1",
            "unanswerable",
            False,
            retrieved=[],
            context=context(status="no_results"),
            latency_ms=latency(10.0),
        ),
        QuestionResult(
            "u2",
            "unanswerable",
            False,
            retrieved=[record(1, None, 0.3)],
            top_score=0.3,
            context=context(),
            latency_ms=latency(12.0),
        ),
    ]


def configuration(**override: Any) -> dict[str, Any]:
    cfg = {
        "agent_key": "test_agent",
        "evaluator_roles": ["coach"],
        "embedding": {"provider": "fake", "model": "m", "revision": None, "dimensions": 4},
        "collection": {"id": "col-1", "name": "test_col", "points_count": 3},
        "retrieval": {"limit": 3, "k_values": list(K), "relevance_threshold": 1},
        "context": {"max_tokens": 4000, "tokenizer": "tiktoken/cl100k_base"},
    }
    for path, value in override.items():
        section, key = path.split("__")
        cfg[section][key] = value
    return cfg


def report(
    run_id: str = "run-1",
    items: list[QuestionResult] | None = None,
    *,
    synthetic: bool = False,
    index_unchanged: bool = True,
    checksum: str = "c" * 64,
    **cfg: Any,
) -> dict[str, Any]:
    items = results() if items is None else items
    return build_report(
        run_id=run_id,
        created_at="2026-12-24T10:00:00+00:00",
        finished_at="2026-12-24T10:01:00+00:00",
        dataset={
            "dataset_version": "unit-v1",
            "schema_version": "1",
            "checksum": checksum,
            "synthetic": synthetic,
            "questions": len(items),
            "answerable": sum(r.answerable for r in items),
            "unanswerable": sum(not r.answerable for r in items),
        },
        software={"git_commit": "abc", "git_dirty": False},
        configuration=configuration(**cfg),
        consistency={"index_unchanged": index_unchanged, "embedding_identity_consistent": True},
        results=items,
        k_values=K,
    )


# --- Aggregation -----------------------------------------------------------------------------------


def test_only_evaluated_questions_with_valid_labels_are_scored() -> None:
    agg = report()["aggregates"]
    a = agg["answerable"]
    assert (a["questions"], a["evaluated"], a["failed"], a["scored"], a["excluded_labels"]) == (4, 3, 1, 2, 1)
    assert a["mrr"] == 0.75 and a["recall@1"] == 0.5 and a["document_recall@3"] == 0.75
    assert a["empty_rate"] == 0.0 and a["top_score"]["n"] == 3


def test_unanswerable_questions_are_reported_apart_from_quality_metrics() -> None:
    u = report()["aggregates"]["unanswerable"]
    assert u["questions"] == 2 and u["empty_rate"] == 0.5 and u["mean_results"] == 0.5
    assert "mrr" not in u and "recall@1" not in u


def test_context_reliability_labels_and_failures() -> None:
    rep = report()
    c, rel = rep["aggregates"]["context"], rep["aggregates"]["reliability"]
    assert c["contexts"] == 5 and c["status_counts"] == {"no_results": 1, "ok": 4}
    assert c["context_recall"] == 0.75 and c["relevant_lost"] == {"over_budget": 1}
    assert c["budget_compliance"] == 1.0
    assert rel == {
        "queries": 6,
        "failed": 1,
        "failure_codes": {"query_embedding_unavailable": 1},
        "unauthorized_results": 0,
        "budget_violations": 0,
    }
    assert rep["failures"] == [{"question_id": "a4", "error_code": "query_embedding_unavailable"}]
    assert rep["labels"] == {"status_counts": {"ok": 5, "stale": 1}, "excluded_questions": ["a3"]}


def test_latency_keeps_the_cold_query_out_of_the_warm_distribution() -> None:
    total = report()["latency_ms"]["total_ms"]
    assert total["cold"] == 100.0
    assert total["warm"]["n"] == 4 and total["warm"]["max"] == 30.0 and total["warm"]["p95"] is None


def test_categories_are_aggregated_separately() -> None:
    by = report()["by_category"]
    assert set(by) == {"factual", "topic", "unanswerable"}
    assert by["factual"]["scored"] == 2 and by["topic"]["scored"] == 0 and by["topic"]["mrr"] is None
    assert "scored" not in by["unanswerable"]


def test_a_run_where_every_query_failed_still_reports() -> None:
    failed = [QuestionResult("a1", "factual", True, outcome="failed", error_code="x")]
    rep = report(items=failed)
    assert rep["aggregates"]["answerable"]["mrr"] is None
    assert rep["latency_ms"]["total_ms"]["cold"] is None
    assert "Retrieval evaluation run-1" in render_markdown(rep)


# --- Markdown and files ------------------------------------------------------------------------------


def test_markdown_flags_synthetic_data_and_index_changes() -> None:
    plain = render_markdown(report())
    assert "Synthetic dataset" not in plain and "index changed" not in plain
    flagged = render_markdown(report(synthetic=True, index_unchanged=False))
    assert "**Synthetic dataset.**" in flagged and "not benchmark results" in flagged
    assert "**The index changed during this run.**" in flagged
    assert "## Known limitations" in flagged and "`a4` (query_embedding_unavailable)" in flagged


def test_reports_carry_ids_but_never_query_text(tmp_path: Path) -> None:
    rep = report()
    text = json.dumps(rep) + render_markdown(rep)
    assert SECRET_QUERY not in text
    assert all("query" not in q for q in rep["questions"])  # no query field at all
    paths = write_run(tmp_path, "run-1", rep, render_markdown(rep))
    assert sorted(p.name for p in paths) == ["report.json", "summary.md"]
    assert json.loads((tmp_path / "run-1" / "report.json").read_text(encoding="utf-8")) == rep


def test_private_details_are_written_only_when_given_and_runs_are_never_overwritten(tmp_path: Path) -> None:
    rep = report()
    paths = write_run(tmp_path, "run-2", rep, "md", private={"questions": [{"query": SECRET_QUERY}]})
    assert [p.name for p in paths][-1] == "details.private.json"
    assert SECRET_QUERY not in (tmp_path / "run-2" / "report.json").read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_run(tmp_path, "run-2", rep, "md")


# --- Regression ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        ("answerable.recall@5", "higher"),
        ("answerable.ndcg@10", "higher"),
        ("answerable.mrr", "higher"),
        ("context.context_recall", "higher"),
        ("context.budget_compliance", "higher"),
        ("answerable.empty_rate", "lower"),
        ("unanswerable.empty_rate", "higher"),
        ("reliability.failed", "lower"),
        ("reliability.unauthorized_results", "lower"),
        ("reliability.failure_codes.timeout", "lower"),
        ("context.relevant_lost.over_budget", "lower"),
        ("latency.total_ms.warm.median", "lower"),
        ("latency.total_ms.warm.n", "neutral"),
        ("answerable.top_score.median", "neutral"),
        ("context.status_counts.ok", "neutral"),
        ("answerable.questions", "neutral"),
        ("context.token_utilization", "neutral"),
    ],
)
def test_metric_directions(metric: str, expected: str) -> None:
    assert direction(metric) == expected


def test_flattened_metrics_cover_aggregates_and_latency() -> None:
    flat = flatten_metrics(report())
    assert flat["answerable.mrr"] == 0.75 and flat["latency.total_ms.cold"] == 100.0
    assert "answerable.recall@3" in flat and all(isinstance(v, float) for v in flat.values())


def better(rep: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(rep)
    out["run_id"] = "run-2"
    out["aggregates"]["answerable"]["mrr"] = 0.9
    out["aggregates"]["answerable"]["recall@3"] = 0.25
    out["latency_ms"]["total_ms"]["warm"]["median"] = 999.0
    return out


def test_changes_are_classified_by_direction() -> None:
    base = report()
    comparison = compare_reports(base, better(base))
    assert comparison["comparable"] and comparison["differences"] == []
    assert "answerable.mrr" in comparison["improvements"]
    assert {"answerable.recall@3", "latency.total_ms.warm.median"} <= set(comparison["regressions"])
    row = next(r for r in comparison["metrics"] if r["metric"] == "answerable.mrr")
    assert row["delta"] == pytest.approx(0.15) and row["baseline"] == 0.75
    assert comparison["threshold_result"] == "no thresholds configured"
    md = render_comparison_markdown(comparison)
    assert "answerable.mrr" in md and "improved" in md and "unchanged" in md
    assert "Only configured thresholds pass or fail a run" in md  # latency noise is not a verdict


@pytest.mark.parametrize(
    ("change", "label"),
    [
        ({"checksum": "d" * 64}, "dataset checksum"),
        ({"embedding__model": "other"}, "embedding model"),
        ({"embedding__revision": "rev2"}, "embedding revision"),
        ({"retrieval__k_values": [1, 5]}, "K values"),
        ({"retrieval__relevance_threshold": 2}, "relevance threshold"),
        ({"collection__id": "col-2"}, "collection"),
        ({"context__max_tokens": 1000}, "context budget"),
        ({"index_unchanged": False}, "the index changed during the current run"),
    ],
)
def test_runs_with_different_settings_are_marked_not_comparable(change: dict[str, Any], label: str) -> None:
    comparison = compare_reports(report(), report("run-2", **change))
    assert not comparison["comparable"] and label in comparison["differences"]
    assert "Not comparable" in render_comparison_markdown(comparison)


@pytest.mark.parametrize("which", ["baseline", "current"])
def test_a_synthetic_run_is_never_comparable(which: str) -> None:
    synthetic = report("run-2", synthetic=True)
    pair = (synthetic, report()) if which == "baseline" else (report(), synthetic)
    comparison = compare_reports(*pair, {"answerable.mrr": {"max_decrease": 0.0}})
    assert not comparison["comparable"]
    assert f"the {which} run used a synthetic (or unmarked) dataset" in comparison["differences"]
    (check,) = comparison["thresholds"]
    assert check["result"] == "not applied (no comparable baseline)"


def test_thresholds_on_values_and_on_changes() -> None:
    base = report()
    rules = {
        "answerable.mrr": {"min": 0.8, "max_decrease": 0.01},
        "answerable.recall@3": {"max_decrease": 0.1},
        "latency.total_ms.warm.median": {"max": 2000},
    }
    comparison = compare_reports(base, better(base), rules)
    by_rule = {(t["metric"], t["rule"]): t["result"] for t in comparison["thresholds"]}
    assert by_rule == {
        ("answerable.mrr", "min"): "pass",
        ("answerable.mrr", "max_decrease"): "pass",
        ("answerable.recall@3", "max_decrease"): "fail",
        ("latency.total_ms.warm.median", "max"): "pass",
    }
    assert comparison["threshold_result"] == "fail"


def test_change_rules_are_not_applied_without_a_comparable_baseline() -> None:
    rules = {"answerable.mrr": {"max_decrease": 0.0, "min": 0.5}}
    comparison = compare_reports(report(), report("run-2", checksum="d" * 64), rules)
    results = {t["rule"]: t["result"] for t in comparison["thresholds"]}
    assert results == {"max_decrease": "not applied (no comparable baseline)", "min": "pass"}
    assert comparison["threshold_result"] == "pass"
    alone, overall = apply_thresholds({"answerable.mrr": 0.4}, None, rules, comparable=False)
    assert overall == "fail" and alone[0]["result"].startswith("not applied")


def test_a_missing_metric_fails_its_rule() -> None:
    checks, overall = apply_thresholds({}, {}, {"answerable.recall@99": {"min": 0.1}}, comparable=True)
    assert checks[0]["result"] == "fail (metric missing)" and overall == "fail"


def test_threshold_files_are_validated(tmp_path: Path) -> None:
    path = tmp_path / "t.json"
    path.write_text(json.dumps({"version": 1, "rules": {"answerable.mrr": {"min": 0.5}}}), encoding="utf-8")
    assert load_thresholds(path) == {"answerable.mrr": {"min": 0.5}}
    for bad in (
        {"rules": {}},
        {"version": 1, "rules": {"m": {}}},
        {"version": 1, "rules": {"m": {"at_least": 1}}},
        {"version": 1, "rules": {"m": {"min": "high"}}},
        {"version": 1, "rules": {"m": {"min": True}}},
    ):
        path.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError):
            load_thresholds(path)


# --- Runner guards and configuration capture -------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://u:p@ep-quiet-1234.eu-central-1.aws.neon.tech/db",
        "postgresql+asyncpg://u:p@10.0.0.5:5432/db",
        "postgresql+asyncpg://u:p@db.example.com/db",
    ],
)
def test_only_a_database_on_this_machine_is_accepted(settings: Settings, url: str) -> None:
    remote = settings.model_copy(update={"DATABASE_URL": SecretStr(url)})
    with pytest.raises(EvaluationPrerequisiteError) as caught:
        ensure_local_database(remote)
    assert ":p@" not in str(caught.value)  # the password never appears
    local = settings.model_copy(
        update={"DATABASE_URL": SecretStr("postgresql+asyncpg://u:p@127.0.0.1:5433/x_test")}
    )
    ensure_local_database(local)


@pytest.mark.parametrize(
    ("options", "problem"),
    [
        (EvaluationOptions("r", k_values=()), "positive integers"),
        (EvaluationOptions("r", k_values=(0, 1)), "positive integers"),
        (EvaluationOptions("r", k_values=(1, 1)), "distinct"),
        (EvaluationOptions("r", k_values=(1, 5), limit=3), "at most the retrieval limit"),
        (EvaluationOptions("r", k_values=(1,), limit=999), "RETRIEVAL_MAX_LIMIT"),
        (EvaluationOptions("r", relevance_threshold=0), "relevance threshold"),
        (EvaluationOptions("r", max_tokens=0), "max_tokens"),
    ],
)
def test_invalid_options_are_refused(settings: Settings, options: EvaluationOptions, problem: str) -> None:
    assert any(problem in p for p in validate_options(options, settings))


def test_default_options_are_valid(settings: Settings) -> None:
    options = EvaluationOptions("r")
    assert validate_options(options, settings) == [] and options.resolved_limit() == 10


def test_captured_configuration_contains_no_secret(settings: Settings) -> None:
    secrets = {
        "RETRIEVAL_AUDIT_HMAC_KEY": SecretStr("hmac-secret-value-0123456789abcdef"),
        "QUERY_EMBEDDING_SERVICE_TOKEN": SecretStr("service-token-value-0123456789"),
        "QDRANT_API_KEY": SecretStr("qdrant-key-value-0123456789"),
        "DATABASE_URL": SecretStr("postgresql+asyncpg://u:db-password-value@127.0.0.1:5433/x_test"),
    }
    cfg = settings.model_copy(update=secrets)
    collection = SimpleNamespace(
        id="c", name="test_c", space_key="s", config_version=1, distance="cosine", normalization="l2"
    )
    captured = json.dumps(
        capture_configuration(cfg, collection, EvaluationOptions("r"), "agent", frozenset({"coach"}), 3)  # type: ignore[arg-type]
    )
    for value in ("hmac-secret-value", "service-token-value", "qdrant-key-value", "db-password-value"):
        assert value not in captured
    assert '"k_values": [1, 3, 5, 10]' in captured and '"limit": 10' in captured
