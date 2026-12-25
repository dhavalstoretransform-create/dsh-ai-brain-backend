"""Stage 3.8.6 retrieval evaluation: validate datasets, run evaluations, compare runs.

Usage (from the backend folder, virtual environment active):

    # Schema and label-rule checks (no database):
    python -m scripts.evaluate_retrieval validate evaluation/datasets/my-dataset.json
    # ... plus a read-only check of every gold chunk against the LOCAL database:
    python -m scripts.evaluate_retrieval validate DATASET --check-db --agent KEY --email EVALUATOR

    # Evaluate through the real retrieval and context assembly (LOCAL database only):
    python -m scripts.evaluate_retrieval run DATASET --agent KEY --email EVALUATOR \\
        [--k 1,3,5,10] [--limit 10] [--max-tokens 4000] [--relevance-threshold 1] [--run-id ID] \\
        [--output-dir evaluation/runs] [--baseline PATH/report.json] [--thresholds FILE] [--include-sensitive]

    # Compare two runs (and apply project thresholds, if any):
    python -m scripts.evaluate_retrieval compare BASELINE/report.json CURRENT/report.json [--thresholds FILE]

    # Help annotators: write each question's top retrieved chunks to a PRIVATE local file:
    python -m scripts.evaluate_retrieval candidates DATASET --agent KEY --email EVALUATOR [--question ID]

The evaluator (--email) is an existing local user; their real roles are used. The agent must already
be active and mapped to one of their roles: this tool never activates agents or grants access. Each
query writes one retrieval audit row (HMAC of the query, never the text). Reports contain question
ids, not query text or document content; --include-sensitive adds a details.private.json file.

Exit codes: 0 done, 1 invalid dataset, 2 prerequisites not met, 3 a configured threshold failed.
"""

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import Settings, get_settings
from app.database.session import Database
from app.integrations.qdrant.client import QdrantConnection
from app.integrations.qdrant.index import QdrantVectorIndex
from app.integrations.query_embedding import QueryEmbeddingClient
from app.modules.evaluation.dataset import DatasetError, LoadedDataset, load_dataset
from app.modules.evaluation.regression import compare_reports, load_thresholds
from app.modules.evaluation.report import render_comparison_markdown, render_markdown, write_run
from app.modules.evaluation.runner import (
    EvaluationOptions,
    EvaluationPrerequisiteError,
    check_prerequisites,
    ensure_local_database,
    load_evaluator,
    run_evaluation,
    verify_labels,
)
from app.modules.retrieval import search as retrieval
from app.modules.retrieval.hashing import QueryHasher

RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
DEFAULT_OUTPUT = Path("evaluation/runs")
ANNOTATION_DIR = Path("evaluation/annotation")


def software_revision() -> dict[str, Any]:
    executable = shutil.which("git")

    def git(*args: str) -> str | None:
        if executable is None:
            return None
        try:
            # Fixed git arguments only; nothing here comes from user input.
            done = subprocess.run(  # noqa: S603
                [executable, *args], capture_output=True, text=True, timeout=10, check=False
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    commit = git("rev-parse", "HEAD")
    status = git("status", "--porcelain", "--untracked-files=no")
    return {"git_commit": commit, "git_dirty": bool(status) if status is not None else None}


def _load(path: str, settings: Settings) -> LoadedDataset:
    return load_dataset(path, max_query_chars=settings.QUERY_EMBEDDING_MAX_QUERY_CHARS)


def _print_dataset_errors(exc: DatasetError) -> None:
    print(f"Invalid dataset ({len(exc.issues)} problem(s)):")
    for issue in exc.issues:
        print(f"  - {issue}")


class Services:
    """The production building blocks, as the API creates them."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.database = Database(settings)
        self.qdrant = QdrantConnection(settings)
        self.embedder = QueryEmbeddingClient.from_settings(settings)
        self.index = QdrantVectorIndex(
            self.qdrant.client, timeout_seconds=settings.RETRIEVAL_QDRANT_TIMEOUT_SECONDS
        )
        self.hasher = QueryHasher.from_settings(settings)

    async def close(self) -> None:
        if self.embedder is not None:
            await self.embedder.close()
        await self.qdrant.close()
        await self.database.dispose()


async def _evaluator(services: Services, email: str) -> Any:
    user = await load_evaluator(services.database.session_factory, email)
    if user is None:
        raise EvaluationPrerequisiteError(["no active user with that email"])
    return user


async def cmd_validate(args: argparse.Namespace, settings: Settings) -> int:
    try:
        loaded = _load(args.dataset, settings)
    except DatasetError as exc:
        _print_dataset_errors(exc)
        return 1
    d = loaded.dataset
    answerable = sum(q.answerable for q in d.questions)
    print(
        f"valid: {d.dataset_version} (schema {d.schema_version}), {len(d.questions)} questions "
        f"({answerable} answerable, {len(d.questions) - answerable} unanswerable)"
    )
    print(f"checksum {loaded.checksum}")
    if d.synthetic:
        print("note: marked synthetic; its labels are fixtures, not owner-validated benchmark labels")
    if not args.check_db:
        return 0
    ensure_local_database(settings)
    services = Services(settings)
    try:
        user = await _evaluator(services, args.email)
        prerequisites = await check_prerequisites(
            services.database.session_factory, settings, user, args.agent, services.embedder, services.index
        )
        async with services.database.session_factory() as session:
            labels = await verify_labels(
                session, prerequisites.agent_id, prerequisites.collection.id, d.questions
            )
    finally:
        await services.close()
    problems = {qid: (status, counts) for qid, (status, counts) in labels.items() if status != "ok"}
    print(f"labels: {len(labels) - len(problems)} question(s) ok, {len(problems)} with problems")
    for qid, (status, counts) in sorted(problems.items()):
        print(f"  - {qid}: {status} {counts}")
    return 0 if not problems else 1


def _run_id(args: argparse.Namespace, loaded: LoadedDataset) -> str:
    if args.run_id:
        return args.run_id
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return re.sub(r"[^A-Za-z0-9._-]", "-", f"{stamp}-{loaded.dataset.dataset_version}")[:80]


async def cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    try:
        loaded = _load(args.dataset, settings)
    except DatasetError as exc:
        _print_dataset_errors(exc)
        return 1
    if loaded.dataset.synthetic and not args.allow_synthetic:
        # A synthetic file needs no validator, so it must not be scored as a benchmark by accident.
        print(
            "refused: the dataset is marked synthetic (fixture labels, not owner-validated); "
            "pass --allow-synthetic to run it as a test"
        )
        return 2
    run_id = _run_id(args, loaded)
    if not RUN_ID.match(run_id):
        print("--run-id: 1-80 letters, digits, '.', '_' or '-'")
        return 2
    output_dir = Path(args.output_dir)
    if (output_dir / run_id).exists():
        print(f"run {run_id} already exists in {output_dir}; choose another --run-id")
        return 2
    rules = load_thresholds(args.thresholds) if args.thresholds else None
    baseline = _read_json(args.baseline) if args.baseline else None
    options = EvaluationOptions(
        run_id=run_id,
        k_values=tuple(args.k),
        limit=args.limit,
        max_tokens=args.max_tokens,
        relevance_threshold=args.relevance_threshold,
        include_sensitive=args.include_sensitive,
    )
    ensure_local_database(settings)
    services = Services(settings)
    try:
        user = await _evaluator(services, args.email)
        run = await run_evaluation(
            loaded,
            session_factory=services.database.session_factory,
            settings=settings,
            user=user,
            agent_key=args.agent,
            embedder=services.embedder,
            index=services.index,
            hasher=services.hasher,
            options=options,
            software=software_revision(),
        )
    finally:
        await services.close()
    comparison = None
    if baseline is not None or rules:
        comparison = compare_reports(baseline or run.report, run.report, rules)
        if baseline is None:
            comparison["baseline_run_id"] = "(none: thresholds on absolute values only)"
        run.report["comparison"] = comparison
    paths = write_run(output_dir, run_id, run.report, render_markdown(run.report, comparison), run.private)
    agg = run.report["aggregates"]
    print(f"run {run_id}: {agg['reliability']['queries']} queries, {agg['reliability']['failed']} failed, "
          f"{agg['answerable']['scored']} answerable scored, index unchanged: "
          f"{run.report['consistency']['index_unchanged']}")  # fmt: skip
    for path in paths:
        print(f"  wrote {path}")
    if run.private is not None:
        print(
            "  details.private.json contains query text and document excerpts: "
            "keep it local, do not commit it"
        )
    if comparison and comparison["threshold_result"] == "fail":
        print("thresholds: FAIL")
        return 3
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    current = json.loads(Path(args.current).read_text(encoding="utf-8"))
    rules = load_thresholds(args.thresholds) if args.thresholds else None
    comparison = compare_reports(baseline, current, rules)
    if args.json:
        print(json.dumps(comparison, indent=2))
    else:
        print(render_comparison_markdown(comparison))
    return 3 if comparison["threshold_result"] == "fail" else 0


async def cmd_candidates(args: argparse.Namespace, settings: Settings) -> int:
    try:
        loaded = _load(args.dataset, settings)
    except DatasetError as exc:
        _print_dataset_errors(exc)
        return 1
    questions = [q for q in loaded.dataset.questions if not args.question or q.id in args.question]
    if not questions:
        print("no matching question")
        return 1
    ensure_local_database(settings)
    services = Services(settings)
    out: list[dict[str, Any]] = []
    try:
        user = await _evaluator(services, args.email)
        await check_prerequisites(
            services.database.session_factory, settings, user, args.agent, services.embedder, services.index
        )
        for question in questions:
            async with services.database.session_factory() as session:
                found = await retrieval.search(
                    session, settings, user, args.agent, question.query, settings.RETRIEVAL_MAX_LIMIT,
                    embedder=services.embedder, index=services.index, hasher=services.hasher,
                )  # fmt: skip
            out.append(
                {
                    "question_id": question.id,
                    "query": question.query,
                    "candidates": [
                        {
                            "rank": rank,
                            "chunk_id": str(item.chunk_id),
                            "document_id": str(item.document_id),
                            "version_id": str(item.version_id),
                            "score": item.score,
                            "title": item.document_title,
                            "source_url": item.source_url,
                            "heading_path": item.heading_path,
                            "content": item.content,
                            "grade": None,
                        }
                        for rank, item in enumerate(found.results, start=1)
                    ],
                }
            )
    finally:
        await services.close()
    path = _write_candidates(loaded.dataset.dataset_version, args.agent, out)
    print(
        f"wrote {path} ({len(out)} question(s)). Copy chosen chunk ids and grades into the dataset by hand."
    )
    print("Candidates are only the agent's current top results: relevant chunks it misses must be found too.")
    return 0


def _read_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_candidates(dataset_version: str, agent_key: str, questions: list[dict[str, Any]]) -> Path:
    ANNOTATION_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = ANNOTATION_DIR / f"{dataset_version}-{stamp}.candidates.private.json"
    payload = {"warning": "Document content: keep local, do not commit.", "agent_key": agent_key}
    payload["questions"] = questions
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _k_values(text: str) -> list[int]:
    try:
        values = [int(part) for part in text.split(",") if part.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError("comma-separated positive integers, e.g. 1,3,5,10") from None
    if not values or any(v < 1 for v in values):
        raise argparse.ArgumentTypeError("comma-separated positive integers, e.g. 1,3,5,10")
    return values


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = root.add_subparsers(dest="command", required=True)

    def agent_args(p: argparse.ArgumentParser, required: bool = True) -> None:
        p.add_argument(
            "--agent", required=required, help="the agent's registry key (already active and mapped)"
        )
        p.add_argument("--email", required=required, help="the evaluator: an existing local user")

    v = sub.add_parser("validate", help="validate a dataset")
    v.add_argument("dataset")
    v.add_argument(
        "--check-db", action="store_true", help="also check gold chunks against the local database"
    )
    agent_args(v, required=False)

    r = sub.add_parser("run", help="run an evaluation")
    r.add_argument("dataset")
    agent_args(r)
    r.add_argument("--k", type=_k_values, default=[1, 3, 5, 10], help="K values (default 1,3,5,10)")
    r.add_argument("--limit", type=int, default=None, help="results per query (default: the largest K)")
    r.add_argument(
        "--max-tokens", type=int, default=None, help="context budget (default: CONTEXT_MAX_TOKENS)"
    )
    r.add_argument(
        "--relevance-threshold", type=int, default=1, choices=(1, 2, 3), help="minimum relevant grade"
    )
    r.add_argument("--run-id", default=None, help="default: <UTC timestamp>-<dataset version>")
    r.add_argument("--output-dir", default=str(DEFAULT_OUTPUT))
    r.add_argument("--baseline", default=None, help="a previous report.json to compare with")
    r.add_argument("--thresholds", default=None, help="project thresholds (JSON)")
    r.add_argument(
        "--allow-synthetic",
        action="store_true",
        help="run a dataset marked synthetic (a test, never a benchmark or baseline)",
    )
    r.add_argument(
        "--include-sensitive", action="store_true", help="also write details.private.json (local only)"
    )

    c = sub.add_parser("compare", help="compare two reports")
    c.add_argument("baseline")
    c.add_argument("current")
    c.add_argument("--thresholds", default=None)
    c.add_argument("--json", action="store_true")

    a = sub.add_parser("candidates", help="write top retrieved chunks per question for annotators (private)")
    a.add_argument("dataset")
    agent_args(a)
    a.add_argument("--question", action="append", help="only this question id (repeatable)")
    return root


def main() -> int:
    args = parser().parse_args()
    if args.command == "compare":
        return cmd_compare(args)
    if args.command == "validate" and args.check_db and not (args.agent and args.email):
        print("--check-db needs --agent and --email")
        return 2
    settings = get_settings()
    command = {"validate": cmd_validate, "run": cmd_run, "candidates": cmd_candidates}[args.command]
    try:
        return asyncio.run(command(args, settings))
    except EvaluationPrerequisiteError as exc:
        print("Prerequisites not met:")
        for problem in exc.problems:
            print(f"  - {problem}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
