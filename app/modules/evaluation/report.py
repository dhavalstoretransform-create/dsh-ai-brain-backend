"""Evaluation results, aggregation and reports (Stage 3.8.6).

Reports identify questions by id only. They contain no query text, no document text and no
titles or URLs; chunk and document ids, scores and grades are included. A separate private details
file (queries, titles, content previews) is written only on explicit local opt-in.
"""

import json
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.modules.evaluation import metrics as m
from app.modules.evaluation.context_eval import ContextOutcome

REPORT_VERSION = "1"
LATENCY_STAGES = ("embedding_ms", "qdrant_ms", "retrieval_ms", "context_ms", "total_ms")

KNOWN_LIMITATIONS = [
    "Gold labels are chunk ids of one chunking run: re-chunking a document makes its labels stale "
    "(detected and excluded, never silently scored).",
    "Dense retrieval always returns the nearest chunks: results for unanswerable questions are expected; "
    "their scores are reported to inform a future score threshold, not judged here.",
    "Context coverage is decided at chunk level from the Stage 3.8.5 decisions (a near-duplicate adds no "
    "new word); it does not verify meaning.",
    "Unjudged retrieved chunks count as not relevant, which can understate precision when labels are "
    "incomplete.",
    "Latency depends on the machine, the model device and load; compare runs from the same environment.",
    "Each evaluated query writes one retrieval audit row (outcome, counts and the query HMAC, never the "
    "text).",
]


@dataclass
class RetrievedRecord:
    rank: int
    chunk_id: str
    document_id: str
    score: float
    grade: int | None  # None: not judged
    authorized: bool


@dataclass
class QuestionResult:
    question_id: str
    category: str
    answerable: bool
    label_status: str = "ok"  # ok | stale | inaccessible | missing | document_mismatch
    label_problems: dict[str, int] = field(default_factory=dict)
    outcome: str = "evaluated"  # evaluated | failed
    error_code: str | None = None
    cold: bool = False
    retrieved: list[RetrievedRecord] = field(default_factory=list)
    duplicates: int = 0
    unauthorized: int = 0
    top_score: float | None = None
    metrics: dict[str, float] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    latency_ms: dict[str, float] = field(default_factory=dict)

    @property
    def scored(self) -> bool:
        """Counted in the quality aggregates."""
        return self.outcome == "evaluated" and self.label_status == "ok"


def question_metrics(
    ranked: list[uuid.UUID],
    ranked_documents: list[uuid.UUID],
    grades: dict[uuid.UUID, int],
    relevant_documents: set[uuid.UUID],
    k_values: tuple[int, ...],
    threshold: int,
) -> dict[str, float]:
    relevant = m.relevant_set(grades, threshold)
    out: dict[str, float] = {"reciprocal_rank": m.reciprocal_rank(ranked, relevant)}
    for k in k_values:
        out[f"precision@{k}"] = m.precision_at_k(ranked, relevant, k)
        out[f"recall@{k}"] = m.recall_at_k(ranked, relevant, k)
        out[f"hit_rate@{k}"] = m.hit_at_k(ranked, relevant, k)
        out[f"ndcg@{k}"] = m.ndcg_at_k(ranked, grades, k)
        out[f"document_recall@{k}"] = m.document_recall_at_k(ranked_documents, relevant_documents, k)
        out[f"document_hit_rate@{k}"] = 1.0 if relevant_documents & set(ranked_documents[:k]) else 0.0
    out["chunk_coverage"] = len(relevant & set(ranked)) / len(relevant)
    out["document_coverage"] = len(relevant_documents & set(ranked_documents)) / len(relevant_documents)
    return out


def context_record(outcome: ContextOutcome) -> dict[str, Any]:
    record = asdict(outcome)
    for name in (
        "context_recall_retrieved",
        "context_recall",
        "context_precision",
        "truncation_rate",
        "duplicate_removal_rate",
    ):
        record[name] = getattr(outcome, name)
    return record


def _mean_of(results: list[QuestionResult], key: str, source: str = "metrics") -> float | None:
    values = [r.metrics[key] if source == "metrics" else r.context.get(key) for r in results]
    return m.mean([v for v in values if v is not None])


def _group_stats(results: list[QuestionResult]) -> dict[str, Any]:
    done = [r for r in results if r.outcome == "evaluated"]
    returned = sum(len(r.retrieved) for r in done)
    return {
        "questions": len(results),
        "evaluated": len(done),
        "failed": sum(r.outcome == "failed" for r in results),
        "empty_rate": m.mean([1.0 if not r.retrieved else 0.0 for r in done]),
        "mean_results": m.mean([float(len(r.retrieved)) for r in done]),
        "duplicate_rate": (sum(r.duplicates for r in done) / returned) if returned else None,
        "unauthorized_results": sum(r.unauthorized for r in done),
        "top_score": m.distribution([r.top_score for r in done if r.top_score is not None]).as_dict(),
    }


def answerable_aggregate(results: list[QuestionResult], k_values: tuple[int, ...]) -> dict[str, Any]:
    stats = _group_stats(results)
    scored = [r for r in results if r.scored]
    stats["scored"] = len(scored)
    stats["excluded_labels"] = sum(r.outcome == "evaluated" and r.label_status != "ok" for r in results)
    keys = ["reciprocal_rank", "chunk_coverage", "document_coverage"]
    for k in k_values:
        keys += [
            f"precision@{k}",
            f"recall@{k}",
            f"hit_rate@{k}",
            f"ndcg@{k}",
            f"document_recall@{k}",
            f"document_hit_rate@{k}",
        ]
    for key in keys:
        stats["mrr" if key == "reciprocal_rank" else key] = _mean_of(scored, key) if scored else None
    return stats


def context_aggregate(results: list[QuestionResult]) -> dict[str, Any]:
    done = [r for r in results if r.outcome == "evaluated" and r.context]
    scored = [r for r in done if r.answerable and r.scored]
    lost: Counter[str] = Counter()
    for r in scored:
        lost.update(r.context.get("lost", {}))
    return {
        "contexts": len(done),
        "status_counts": dict(sorted(Counter(r.context["status"] for r in done).items())),
        "context_recall": _mean_of(scored, "context_recall", "context"),
        "context_recall_retrieved": _mean_of(scored, "context_recall_retrieved", "context"),
        "context_precision": _mean_of(scored, "context_precision", "context"),
        "relevant_lost": dict(sorted(lost.items())),
        "relevant_covered_via_duplicate": sum(r.context.get("covered_via_duplicate", 0) for r in scored),
        "relevant_truncated": sum(r.context.get("truncated_relevant", 0) for r in scored),
        "token_utilization": _mean_of(done, "token_utilization", "context"),
        "truncation_rate": _mean_of(done, "truncation_rate", "context"),
        "duplicate_removal_rate": _mean_of(done, "duplicate_removal_rate", "context"),
        "budget_compliance": m.mean([1.0 if r.context["budget_compliant"] else 0.0 for r in done]),
        "provenance_preserved": _mean_of(done, "provenance_preserved", "context"),
    }


def latency_summary(results: list[QuestionResult]) -> dict[str, Any]:
    done = [r for r in results if r.outcome == "evaluated"]
    cold = next((r for r in done if r.cold), None)
    warm = [r for r in done if not r.cold]
    out: dict[str, Any] = {}
    for stage in LATENCY_STAGES:
        out[stage] = {
            "cold": cold.latency_ms.get(stage) if cold else None,
            "warm": m.distribution([r.latency_ms[stage] for r in warm if stage in r.latency_ms]).as_dict(),
        }
    return out


def by_category(results: list[QuestionResult], k_values: tuple[int, ...]) -> dict[str, Any]:
    groups: dict[str, list[QuestionResult]] = {}
    for r in results:
        groups.setdefault(r.category, []).append(r)
    return {
        category: (answerable_aggregate(items, k_values) if items[0].answerable else _group_stats(items))
        for category, items in sorted(groups.items())
    }


def question_record(r: QuestionResult) -> dict[str, Any]:
    record = asdict(r)
    record["scored"] = r.scored
    return record


def build_report(
    *,
    run_id: str,
    created_at: str,
    finished_at: str,
    dataset: dict[str, Any],
    software: dict[str, Any],
    configuration: dict[str, Any],
    consistency: dict[str, Any],
    results: list[QuestionResult],
    k_values: tuple[int, ...],
) -> dict[str, Any]:
    answerable = [r for r in results if r.answerable]
    unanswerable = [r for r in results if not r.answerable]
    failures = [
        {"question_id": r.question_id, "error_code": r.error_code} for r in results if r.outcome == "failed"
    ]
    labels = Counter(r.label_status for r in results)
    return {
        "report_version": REPORT_VERSION,
        "metrics_version": m.METRICS_VERSION,
        "run_id": run_id,
        "created_at": created_at,
        "finished_at": finished_at,
        "dataset": dataset,
        "software": software,
        "configuration": configuration,
        "consistency": consistency,
        "labels": {
            "status_counts": dict(sorted(labels.items())),
            "excluded_questions": sorted(r.question_id for r in results if r.label_status != "ok"),
        },
        "aggregates": {
            "answerable": answerable_aggregate(answerable, k_values),
            "unanswerable": _group_stats(unanswerable),
            "context": context_aggregate(results),
            "reliability": {
                "queries": len(results),
                "failed": len(failures),
                "failure_codes": dict(sorted(Counter(f["error_code"] for f in failures).items())),
                "unauthorized_results": sum(r.unauthorized for r in results),
                "budget_violations": sum(
                    1 for r in results if r.context and not r.context.get("budget_compliant", True)
                ),
            },
        },
        "by_category": by_category(results, k_values),
        "latency_ms": latency_summary(results),
        "failures": failures,
        "questions": [question_record(r) for r in results],
        "limitations": KNOWN_LIMITATIONS,
    }


# --- Markdown -----------------------------------------------------------------------------------------


def _fmt(value: Any, digits: int = 3) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _row(*cells: Any) -> str:
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def render_markdown(report: dict[str, Any], comparison: dict[str, Any] | None = None) -> str:
    cfg, ds, agg = report["configuration"], report["dataset"], report["aggregates"]
    k_values = cfg["retrieval"]["k_values"]
    a, u, c, rel = agg["answerable"], agg["unanswerable"], agg["context"], agg["reliability"]
    lines = [
        f"# Retrieval evaluation {report['run_id']}",
        "",
        "Question ids only: no query text or document content appears in this report.",
        "",
    ]
    if ds.get("synthetic"):
        lines += [
            "> **Synthetic dataset.** These labels are test fixtures, not owner-validated: the "
            "numbers below are not benchmark results.",
            "",
        ]
    if not report["consistency"].get("index_unchanged", True):
        lines += [
            "> **The index changed during this run.** Results mix index states and must not be compared.",
            "",
        ]
    lines += [
        "## Run",
        "",
        "| | |",
        "|---|---|",
        f"| Dataset | `{ds['dataset_version']}` (schema {ds['schema_version']}), {ds['questions']} questions "
        f"({ds['answerable']} answerable, {ds['unanswerable']} unanswerable) |",
        f"| Dataset checksum | `{ds['checksum'][:16]}…` |",
        f"| Git commit | `{_fmt(report['software'].get('git_commit'))}`"
        f"{' (uncommitted changes)' if report['software'].get('git_dirty') else ''} |",
        f"| Embedding | {cfg['embedding']['provider']} `{cfg['embedding']['model']}` @ "
        f"`{_fmt(cfg['embedding']['revision'])}`, {cfg['embedding']['dimensions']} dims |",
        f"| Collection | `{cfg['collection']['name']}` ({cfg['collection']['id']}), "
        f"{_fmt(cfg['collection'].get('points_count'))} points |",
        f"| Agent | `{cfg['agent_key']}` as roles {', '.join(cfg['evaluator_roles'])} |",
        f"| Retrieval | limit {cfg['retrieval']['limit']}, K = {', '.join(map(str, k_values))}, "
        f"relevant = grade ≥ {cfg['retrieval']['relevance_threshold']} |",
        f"| Context | {cfg['context']['max_tokens']} tokens ({cfg['context']['tokenizer']}) |",
        f"| Metrics version | {report['metrics_version']} |",
        f"| Started / finished | {report['created_at']} / {report['finished_at']} |",
        "",
        "## Answerable questions",
        "",
        f"{a['scored']} scored of {a['questions']} ({a['failed']} failed, {a['excluded_labels']} "
        f"excluded for label problems). MRR {_fmt(a['mrr'])}, chunk coverage {_fmt(a['chunk_coverage'])}, "
        f"document coverage {_fmt(a['document_coverage'])}, empty results {_fmt(a['empty_rate'])}.",
        "",
        "| K | Precision | Recall | Hit rate | nDCG | Doc recall | Doc hit rate |",
        "|---|---|---|---|---|---|---|",
    ]
    for k in k_values:
        names = ("precision", "recall", "hit_rate", "ndcg", "document_recall", "document_hit_rate")
        lines.append(_row(k, *(_fmt(a[f"{name}@{k}"]) for name in names)))
    lines += [
        "",
        "## Unanswerable questions",
        "",
        f"{u['evaluated']} evaluated of {u['questions']}. Empty results {_fmt(u['empty_rate'])}, "
        f"mean results {_fmt(u['mean_results'], 1)}, median top score {_fmt(u['top_score']['median'])} "
        f"(answerable: {_fmt(a['top_score']['median'])}).",
        "",
        "## Context assembly",
        "",
        f"Context recall {_fmt(c['context_recall'])} "
        f"(of retrieved relevant: {_fmt(c['context_recall_retrieved'])}), "
        f"context precision {_fmt(c['context_precision'])}, "
        f"token utilisation {_fmt(c['token_utilization'])}, "
        f"truncation rate {_fmt(c['truncation_rate'])}, "
        f"duplicate removal {_fmt(c['duplicate_removal_rate'])}, "
        f"budget compliance {_fmt(c['budget_compliance'])}, "
        f"provenance preserved {_fmt(c['provenance_preserved'])}.",
        f"Relevant chunks covered through a kept duplicate: {c['relevant_covered_via_duplicate']}; "
        f"truncated: {c['relevant_truncated']}; lost: {c['relevant_lost'] or 'none'}. "
        f"Statuses: {c['status_counts']}.",
        "",
        "## Reliability",
        "",
        f"{rel['queries']} queries, {rel['failed']} failed {rel['failure_codes'] or ''}; "
        f"unauthorized results {rel['unauthorized_results']}; "
        f"budget violations {rel['budget_violations']}; index unchanged: "
        f"{_fmt(report['consistency'].get('index_unchanged'))}; one embedding identity: "
        f"{_fmt(report['consistency'].get('embedding_identity_consistent'))}.",
    ]
    if report["failures"]:
        lines.append(
            "Failed questions: "
            + ", ".join(f"`{f['question_id']}` ({f['error_code']})" for f in report["failures"])
        )
    if report["labels"]["excluded_questions"]:
        lines.append(
            f"Excluded for label problems {report['labels']['status_counts']}: "
            + ", ".join(f"`{q}`" for q in report["labels"]["excluded_questions"])
        )
    lines += [
        "",
        "## Latency (ms)",
        "",
        "| Stage | Cold | Warm n | Median | p95 | Max |",
        "|---|---|---|---|---|---|",
    ]
    for stage, values in report["latency_ms"].items():
        w = values["warm"]
        cells = (_fmt(values["cold"], 1), w["n"], _fmt(w["median"], 1), _fmt(w["p95"], 1), _fmt(w["max"], 1))
        lines.append(_row(stage.removesuffix("_ms"), *cells))
    lines += [
        "",
        f"p95 is shown from {m.MIN_P95_SAMPLES} warm samples.",
        "",
        "## By category",
        "",
        "| Category | Questions | Scored | Recall@max K | nDCG@max K | MRR | Empty rate |",
        "|---|---|---|---|---|---|---|",
    ]
    top = max(k_values)
    for category, stats in report["by_category"].items():
        cells = (stats.get("scored"), stats.get(f"recall@{top}"), stats.get(f"ndcg@{top}"), stats.get("mrr"))
        lines.append(_row(category, stats["questions"], *(_fmt(v) for v in cells), _fmt(stats["empty_rate"])))
    if comparison is not None:
        lines += ["", render_comparison_markdown(comparison, heading_level=2)]
    lines += ["", "## Known limitations", ""] + [f"- {item}" for item in report["limitations"]]
    return "\n".join(lines) + "\n"


def render_comparison_markdown(comparison: dict[str, Any], heading_level: int = 1) -> str:
    h = "#" * heading_level
    lines = [f"{h} Comparison with {comparison['baseline_run_id']}", ""]
    if not comparison["comparable"]:
        lines += ["> **Not comparable:** " + "; ".join(comparison["differences"]) + ".", ""]
    lines += ["| Metric | Baseline | Current | Change | |", "|---|---|---|---|---|"]
    for row in comparison["metrics"]:
        if row["change"] == "unchanged":
            continue
        lines.append(
            _row(
                row["metric"], _fmt(row["baseline"]), _fmt(row["current"]), _fmt(row["delta"]), row["change"]
            )
        )
    unchanged = sum(row["change"] == "unchanged" for row in comparison["metrics"])
    lines += ["", f"{unchanged} metric(s) unchanged."]
    if any(r["metric"].startswith("latency.") and r["change"] != "unchanged" for r in comparison["metrics"]):
        lines.append(
            "Latency always differs a little between runs (machine, load, caches): improved / regressed "
            "here only gives the direction. Only configured thresholds pass or fail a run."
        )
    if comparison["thresholds"]:
        lines += ["", f"{h}# Thresholds", "", "| Rule | Value | Result |", "|---|---|---|"]
        for rule in comparison["thresholds"]:
            lines.append(
                _row(
                    f"{rule['metric']} {rule['rule']} {_fmt(rule['limit'])}",
                    _fmt(rule["value"]),
                    rule["result"],
                )
            )
        lines += ["", f"Overall: **{comparison['threshold_result']}**"]
    return "\n".join(lines)


# --- Files -----------------------------------------------------------------------------------------------


def write_run(
    output_dir: Path,
    run_id: str,
    report: dict[str, Any],
    markdown: str,
    private: dict[str, Any] | None = None,
) -> list[Path]:
    """Write ``<output_dir>/<run_id>/report.json``, ``summary.md`` and, only when given,
    ``details.private.json``. An existing run directory is never overwritten."""
    target = output_dir / run_id
    target.mkdir(parents=True, exist_ok=False)
    paths = [target / "report.json", target / "summary.md"]
    paths[0].write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    paths[1].write_text(markdown, encoding="utf-8")
    if private is not None:
        path = target / "details.private.json"
        path.write_text(json.dumps(private, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        paths.append(path)
    return paths
