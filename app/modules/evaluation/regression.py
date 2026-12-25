"""Compare two evaluation reports and apply project thresholds (Stage 3.8.6).

Three things are kept apart:
* **absolute values** of the current run;
* **changes** from the baseline (improved / regressed / unchanged, by the metric's direction);
* **threshold decisions** (pass / fail), only for rules the project configures. No threshold is
  built in: set them once a baseline on owner-validated data exists.

Runs are **comparable** only with the same dataset checksum, metrics version, K values, relevance
threshold, embedding model and revision, and collection. Otherwise the comparison says so; it never
silently mixes configurations, and threshold rules on changes are not applied.

Thresholds file (JSON)::

    {"version": 1, "rules": {
        "answerable.recall@5": {"min": 0.7},
        "answerable.ndcg@10": {"max_decrease": 0.02},
        "latency.retrieval_ms.warm.p95": {"max": 800}
    }}

``min`` / ``max`` apply to the current value; ``max_decrease`` / ``max_increase`` to the change from
the baseline. A metric missing from the report fails its rule.
"""

import json
from pathlib import Path
from typing import Any

# Counts and descriptive values: a change is reported, but it is neither better nor worse.
NEUTRAL_NAMES = frozenset(
    {
        "questions",
        "evaluated",
        "scored",
        "contexts",
        "n",
        "mean_results",
        "token_utilization",
        "truncation_rate",
        "duplicate_removal_rate",
        "relevant_covered_via_duplicate",
        "relevant_truncated",
        "queries",
    }
)
LOWER_IS_BETTER_NAMES = frozenset(
    {
        "empty_rate",
        "duplicate_rate",
        "unauthorized_results",
        "failed",
        "budget_violations",
        "excluded_labels",
    }
)
COMPARABILITY_FIELDS = (
    ("dataset.checksum", "dataset checksum"),
    ("metrics_version", "metrics version"),
    ("configuration.retrieval.k_values", "K values"),
    ("configuration.retrieval.limit", "retrieval limit"),
    ("configuration.retrieval.relevance_threshold", "relevance threshold"),
    ("configuration.embedding.model", "embedding model"),
    ("configuration.embedding.revision", "embedding revision"),
    ("configuration.embedding.dimensions", "embedding dimensions"),
    ("configuration.collection.id", "collection"),
    ("configuration.context.max_tokens", "context budget"),
    ("configuration.context.tokenizer", "context tokenizer"),
)


def _get(data: dict[str, Any], dotted: str) -> Any:
    value: Any = data
    for part in dotted.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def flatten_metrics(report: dict[str, Any]) -> dict[str, float]:
    """Numeric aggregate metrics as dotted names (``answerable.recall@5``,
    ``latency.retrieval_ms.warm.median``, ``context.context_recall`` ...)."""
    out: dict[str, float] = {}

    def walk(prefix: str, value: Any) -> None:
        if isinstance(value, bool):
            out[prefix] = 1.0 if value else 0.0
        elif isinstance(value, int | float):
            out[prefix] = float(value)
        elif isinstance(value, dict):
            for key, inner in value.items():
                walk(f"{prefix}.{key}" if prefix else str(key), inner)

    walk("", report.get("aggregates", {}))
    walk("latency", report.get("latency_ms", {}))
    return out


def direction(metric: str) -> str:
    """``higher`` / ``lower`` is better, or ``neutral`` (descriptive)."""
    last = metric.rsplit(".", 1)[-1]
    if metric == "unanswerable.empty_rate":
        return "higher"  # an empty answer is right for an unanswerable question
    if last in NEUTRAL_NAMES or ".top_score." in metric or ".status_counts." in metric:
        return "neutral"
    if metric.startswith("latency.") or last in LOWER_IS_BETTER_NAMES:
        return "lower"
    if ".relevant_lost." in metric or ".failure_codes." in metric:
        return "lower"
    return "higher"


def comparability(baseline: dict[str, Any], current: dict[str, Any]) -> list[str]:
    differences = [
        label for path, label in COMPARABILITY_FIELDS if _get(baseline, path) != _get(current, path)
    ]
    for name, report in (("baseline", baseline), ("current", current)):
        if not _get(report, "consistency.index_unchanged"):
            differences.append(f"the index changed during the {name} run")
        # Fixture labels are not owner-validated: such a run is never a baseline or a regression signal.
        if _get(report, "dataset.synthetic") is not False:
            differences.append(f"the {name} run used a synthetic (or unmarked) dataset")
    return differences


def load_thresholds(path: str | Path) -> dict[str, dict[str, float]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("rules"), dict):
        raise ValueError('thresholds must be {"version": 1, "rules": {...}}')
    rules: dict[str, dict[str, float]] = {}
    for metric, rule in data["rules"].items():
        if not isinstance(rule, dict) or not rule:
            raise ValueError(f"rule for {metric!r} must be an object")
        for kind, limit in rule.items():
            if kind not in {"min", "max", "max_decrease", "max_increase"}:
                raise ValueError(f"unknown rule {kind!r} for {metric!r}")
            if isinstance(limit, bool) or not isinstance(limit, int | float):
                raise ValueError(f"limit of {metric!r} {kind} must be a number")
        rules[metric] = {kind: float(limit) for kind, limit in rule.items()}
    return rules


def apply_thresholds(
    current: dict[str, float],
    baseline: dict[str, float] | None,
    rules: dict[str, dict[str, float]],
    *,
    comparable: bool,
) -> tuple[list[dict[str, Any]], str]:
    results: list[dict[str, Any]] = []
    for metric, rule in sorted(rules.items()):
        value = current.get(metric)
        for kind, limit in rule.items():
            outcome: str
            observed = value
            if kind in {"max_decrease", "max_increase"}:
                if baseline is None or not comparable:
                    outcome = "not applied (no comparable baseline)"
                    observed = None
                elif value is None or metric not in baseline:
                    outcome = "fail (metric missing)"
                else:
                    change = value - baseline[metric]
                    observed = change
                    ok = (-change <= limit) if kind == "max_decrease" else (change <= limit)
                    outcome = "pass" if ok else "fail"
            elif value is None:
                outcome = "fail (metric missing)"
            else:
                outcome = "pass" if (value >= limit if kind == "min" else value <= limit) else "fail"
            results.append(
                {"metric": metric, "rule": kind, "limit": limit, "value": observed, "result": outcome}
            )
    if not results:
        return results, "no thresholds configured"
    return results, "fail" if any(r["result"].startswith("fail") for r in results) else "pass"


def compare_reports(
    baseline: dict[str, Any], current: dict[str, Any], rules: dict[str, dict[str, float]] | None = None
) -> dict[str, Any]:
    differences = comparability(baseline, current)
    before, after = flatten_metrics(baseline), flatten_metrics(current)
    rows = []
    for metric in sorted(set(before) | set(after)):
        b, a = before.get(metric), after.get(metric)
        delta = None if a is None or b is None else a - b
        way = direction(metric)
        if delta is None:
            change = "added" if b is None else "removed"
        elif abs(delta) < 1e-12:
            change = "unchanged"
        elif way == "neutral":
            change = "changed"
        else:
            change = "improved" if (delta > 0) == (way == "higher") else "regressed"
        rows.append(
            {
                "metric": metric,
                "baseline": b,
                "current": a,
                "delta": delta,
                "direction": way,
                "change": change,
            }
        )
    thresholds, overall = apply_thresholds(after, before, rules or {}, comparable=not differences)
    return {
        "baseline_run_id": baseline.get("run_id"),
        "current_run_id": current.get("run_id"),
        "comparable": not differences,
        "differences": differences,
        "metrics": rows,
        "regressions": [r["metric"] for r in rows if r["change"] == "regressed"],
        "improvements": [r["metric"] for r in rows if r["change"] == "improved"],
        "thresholds": thresholds,
        "threshold_result": overall,
    }
