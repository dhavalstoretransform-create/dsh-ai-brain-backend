"""Stage 3.8.6 evaluation runner over the real Stage 3.8.2-3.8.5 path (local *_test database only).

``run_evaluation`` calls the production ``retrieval.search.search`` (real authorisation, audit and
PostgreSQL validation) and ``assemble_context``. The query embedding service (mocked transport)
and Qdrant (scripted index) are the fakes of test_retrieval_search_api.py. Gold labels are the ids
of chunks each test creates, so every expected number below is checked by hand.
"""

import json
import logging
import math
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.knowledge_retrieval import get_query_embedder
from app.modules.evaluation import runner
from app.modules.evaluation.dataset import LoadedDataset, parse_dataset
from app.modules.evaluation.regression import compare_reports
from app.modules.evaluation.report import render_markdown, write_run
from app.modules.evaluation.runner import (
    EvaluationOptions,
    EvaluationPrerequisiteError,
    EvaluationRun,
    load_evaluator,
    run_evaluation,
)
from app.modules.indexing.models import KnowledgeVectorCollection
from app.modules.retrieval.hashing import QueryHasher
from app.modules.vector_store.base import CollectionInfo
from tests.helpers import ApiHelper
from tests.integration.kms_fixtures import active_version, make_actor, make_document, make_source
from tests.integration.test_retrieval_search_api import (
    DIMS,
    ChunkRef,
    Ctx,
    ListHandler,
    chunk_refs,
    hit,
    make_ctx,
)

pytestmark = pytest.mark.postgres

FACTUAL = "How long does a coaching session last?"
MULTI = "Compare the booking guide with the second guide."
UNANSWERABLE = "What is the weather on Mars today?"


class ReadyEmbedder:
    """The real 3.8.3 client (mocked transport) with a scripted readiness answer."""

    def __init__(self, inner: Any, ready: bool = True) -> None:
        self._inner, self._ready = inner, ready

    async def ready(self) -> bool:
        return self._ready

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class Extra:
    def __init__(self, second: list[ChunkRef], hidden: list[ChunkRef], stale: list[ChunkRef]) -> None:
        self.second, self.hidden, self.stale = second, hidden, stale


def extend_world(ctx: Ctx) -> Extra:
    """A second readable document, a document in a source the agent has no rule for (inaccessible),
    and a document whose chunks are verified only in another collection (stale for this one)."""

    async def _extend(session: AsyncSession) -> Extra:
        actor = await make_actor(session)
        collection = await session.get(KnowledgeVectorCollection, ctx.world.collection_id)
        second = await make_document(session, ctx.world.source_id, title="Second guide")
        _, second_chunks = await active_version(session, actor, second.id, chunks=2, collection=collection)
        hidden_source = await make_source(session)
        hidden = await make_document(session, hidden_source.id, title="Hidden")
        _, hidden_chunks = await active_version(session, actor, hidden.id, chunks=1, collection=collection)
        old = await make_document(session, ctx.world.source_id, title="Elsewhere")
        _, old_chunks = await active_version(session, actor, old.id, chunks=1)
        extra = Extra(
            await chunk_refs(session, second_chunks),
            await chunk_refs(session, hidden_chunks),
            await chunk_refs(session, old_chunks),
        )
        await session.commit()
        return extra

    return ctx.run(_extend)


def gold(ref: ChunkRef, grade: int, document: uuid.UUID | None = None) -> dict[str, Any]:
    return {"chunk_id": str(ref.id), "document_id": str(document or ref.document_id), "grade": grade}


def question(qid: str, query: str, category: str, *labels: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": qid,
        "query": query,
        "category": category,
        "answerable": category != "unanswerable",
        "relevant_chunks": list(labels),
    }


def dataset(*questions: dict[str, Any]) -> LoadedDataset:
    return parse_dataset(
        {
            "schema_version": "1",
            "dataset_version": "integration-v1",
            "language": "en",
            "synthetic": True,
            "description": "Integration test fixture.",
            "questions": list(questions),
        }
    )


def evaluator(ctx: Ctx, role: str = "coach", **create: Any) -> Any:
    email = f"eval-{role}-{uuid.uuid4().hex[:6]}@example.com"
    ctx.api.create_user(email, roles=[role], **create)
    db = ctx.api.app.state.database
    return ctx.api.client.portal.call(load_evaluator, db.session_factory, email)  # type: ignore[union-attr]


def evaluate(
    ctx: Ctx,
    loaded: LoadedDataset,
    *,
    user: Any = None,
    ready: bool = True,
    settings: Any = None,
    **options: Any,
) -> EvaluationRun:
    settings = settings or ctx.api.app.state.settings
    user = user or evaluator(ctx)
    client = ctx.api.app.dependency_overrides[get_query_embedder]()

    async def _run() -> EvaluationRun:
        return await run_evaluation(
            loaded,
            session_factory=ctx.api.app.state.database.session_factory,
            settings=settings,
            user=user,
            agent_key=ctx.world.agent_key,
            embedder=ReadyEmbedder(client, ready),
            index=ctx.index,
            hasher=QueryHasher.from_settings(settings),
            options=EvaluationOptions(**({"run_id": "it-run", "k_values": (1, 3)} | options)),
            software={"git_commit": None, "git_dirty": None},
        )

    return ctx.api.client.portal.call(_run)  # type: ignore[union-attr]


@contextmanager
def captured_logs() -> Iterator[ListHandler]:
    """Every log line; attach after the app is created (it configures logging on start)."""
    handler = ListHandler()
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


def by_id(run: EvaluationRun) -> dict[str, Any]:
    return {q["question_id"]: q for q in run.report["questions"]}


# --- End to end --------------------------------------------------------------------------------------


def test_a_run_scores_hand_checked_metrics_through_the_production_path(
    make_api: Callable[..., ApiHelper], tmp_path: Path
) -> None:
    ctx = make_ctx(make_api)
    extra = extend_world(ctx)
    c0, c1, c2 = ctx.world.chunks
    s0 = extra.second[0]
    ctx.index.hits = [hit(c1, 0.9), hit(c0, 0.8), hit(s0, 0.7), hit(c2, 0.6)]
    loaded = dataset(
        question("q-factual", FACTUAL, "factual", gold(c0, 3), gold(c1, 1)),
        question("q-multi", MULTI, "multi_document", gold(c0, 2), gold(s0, 2)),
        question("q-none", UNANSWERABLE, "unanswerable"),
    )
    with captured_logs() as logs:
        run = evaluate(ctx, loaded, limit=4)
    questions = by_id(run)

    factual = questions["q-factual"]["metrics"]
    assert [r["chunk_id"] for r in questions["q-factual"]["retrieved"]] == [
        str(c.id) for c in (c1, c0, s0, c2)
    ]
    assert factual["precision@1"] == 1.0 and factual["recall@1"] == 0.5 and factual["recall@3"] == 1.0
    assert factual["reciprocal_rank"] == 1.0
    assert factual["ndcg@3"] == pytest.approx((1 + 7 / math.log2(3)) / (7 + 1 / math.log2(3)))
    multi = questions["q-multi"]["metrics"]
    assert multi["precision@1"] == 0.0 and multi["reciprocal_rank"] == 0.5 and multi["recall@3"] == 1.0
    assert multi["document_recall@1"] == 0.5 and multi["document_recall@3"] == 1.0
    assert questions["q-none"]["metrics"] == {} and questions["q-none"]["scored"] is True

    agg = run.report["aggregates"]
    assert agg["answerable"]["scored"] == 2 and agg["answerable"]["mrr"] == 0.75
    assert agg["unanswerable"]["empty_rate"] == 0.0 and agg["unanswerable"]["mean_results"] == 4.0
    assert agg["context"]["context_recall"] == 1.0 and agg["context"]["budget_compliance"] == 1.0
    assert agg["context"]["provenance_preserved"] == 1.0
    assert agg["reliability"] == {
        "queries": 3,
        "failed": 0,
        "failure_codes": {},
        "unauthorized_results": 0,
        "budget_violations": 0,
    }
    consistency = run.report["consistency"]
    assert consistency["index_unchanged"] and consistency["embedding_identity_consistent"]
    assert consistency["embedding_identities"] == [["fake", "retrieval-fixture", None, DIMS]]
    cfg = run.report["configuration"]
    assert cfg["collection"]["id"] == str(ctx.world.collection_id) and cfg["retrieval"]["limit"] == 4
    assert cfg["agent_key"] == ctx.world.agent_key and cfg["evaluator_roles"] == ["coach"]
    assert run.report["latency_ms"]["total_ms"]["cold"] is not None
    assert run.report["latency_ms"]["total_ms"]["warm"]["n"] == 2

    # Every query went through search: one audit row each, never the query text.
    events = ctx.events()
    assert len(events) == 3 and {e["outcome"] for e in events} == {"ok"}
    stored = json.dumps([{k: str(v) for k, v in e.items()} for e in events])
    log_text = "\n".join(logs.lines)
    report_text = json.dumps(run.report) + render_markdown(run.report)
    for query in (FACTUAL, MULTI, UNANSWERABLE):
        assert query not in stored and query not in log_text and query not in report_text
    assert "evaluation.question id=q-factual outcome=evaluated" in log_text
    assert "test_retrieval_" in report_text and "Booking guide" not in report_text  # ids, not titles

    # Nothing private is produced unless asked for.
    assert run.private is None
    paths = write_run(tmp_path, "it-run", run.report, render_markdown(run.report), run.private)
    assert sorted(p.name for p in paths) == ["report.json", "summary.md"]


def test_sensitive_details_only_on_explicit_opt_in(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api)
    ctx.all_hit(0.9, 0.8, 0.7)
    run = evaluate(
        ctx, dataset(question("q", FACTUAL, "factual", gold(ctx.world.chunks[0], 3))), include_sensitive=True
    )
    assert run.private is not None and run.private["questions"][0]["query"] == FACTUAL
    assert run.private["questions"][0]["retrieved"][0]["title"] == "Booking guide"
    assert FACTUAL not in json.dumps(run.report)


# --- Authorisation and labels ------------------------------------------------------------------------


def test_a_result_the_agent_may_not_read_is_never_credited(
    make_api: Callable[..., ApiHelper], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_ctx(make_api)
    c0, c1, _ = ctx.world.chunks
    ctx.all_hit(0.9, 0.8, 0.7)  # c0, c1, c2
    real = runner.authorize_chunk_ids
    calls = 0

    async def revoked_after_label_check(session: AsyncSession, agent_id: Any, ids: Any, **kw: Any) -> Any:
        # The label check (first call) still sees c0; the access re-check after search does not,
        # as if its rule were revoked mid-run.
        nonlocal calls
        calls += 1
        allowed = await real(session, agent_id, ids, **kw)
        return allowed if calls == 1 else [c for c in allowed if c.id != c0.id]

    monkeypatch.setattr(runner, "authorize_chunk_ids", revoked_after_label_check)
    run = evaluate(ctx, dataset(question("q", FACTUAL, "factual", gold(c0, 3), gold(c1, 2))))
    (q,) = run.report["questions"]
    assert q["unauthorized"] == 1 and [r["authorized"] for r in q["retrieved"]] == [False, True, True]
    m = q["metrics"]
    assert m["precision@1"] == 0.0 and m["reciprocal_rank"] == 0.5
    assert m["recall@3"] == 0.5  # the gold set keeps both chunks: the refused one is a miss
    assert q["context"]["relevant_total"] == 1
    assert run.report["aggregates"]["reliability"]["unauthorized_results"] == 1


def test_label_problems_exclude_questions_from_quality_scores(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api)
    extra = extend_world(ctx)
    c0, c1, _ = ctx.world.chunks
    ctx.all_hit(0.9, 0.8, 0.7)
    missing = {"chunk_id": str(uuid.uuid4()), "document_id": str(uuid.uuid4()), "grade": 3}
    loaded = dataset(
        question("ok", FACTUAL, "factual", gold(c0, 3)),
        question("missing", FACTUAL, "factual", gold(c0, 3), missing),
        question("mismatch", FACTUAL, "factual", gold(c1, 3, extra.second[0].document_id)),
        question("stale", FACTUAL, "factual", gold(extra.stale[0], 3)),
        question("hidden", FACTUAL, "factual", gold(extra.hidden[0], 3)),
    )
    run = evaluate(ctx, loaded)
    q = by_id(run)
    assert {k: v["label_status"] for k, v in q.items()} == {
        "ok": "ok",
        "missing": "missing",
        "mismatch": "document_mismatch",
        "stale": "stale",
        "hidden": "inaccessible",
    }
    assert q["missing"]["label_problems"] == {"missing": 1}
    assert all(v["outcome"] == "evaluated" for v in q.values())  # still run for reliability and latency
    assert [k for k, v in q.items() if v["metrics"]] == ["ok"]
    a = run.report["aggregates"]["answerable"]
    assert a["scored"] == 1 and a["excluded_labels"] == 4 and a["mrr"] == 1.0
    assert run.report["labels"]["excluded_questions"] == ["hidden", "mismatch", "missing", "stale"]
    assert "Excluded for label problems" in render_markdown(run.report)


# --- Failures and consistency -----------------------------------------------------------------------


def test_a_failing_query_is_recorded_and_the_run_continues(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api)
    ctx.all_hit(0.9, 0.8, 0.7)
    ctx.service.mode = "down"
    loaded = dataset(
        question("a", FACTUAL, "factual", gold(ctx.world.chunks[0], 3)),
        question("b", UNANSWERABLE, "unanswerable"),
    )
    run = evaluate(ctx, loaded)
    assert [(q["outcome"], q["error_code"] is not None) for q in run.report["questions"]] == [
        ("failed", True),
        ("failed", True),
    ]
    rel = run.report["aggregates"]["reliability"]
    assert rel["failed"] == 2 and sum(rel["failure_codes"].values()) == 2
    assert run.report["aggregates"]["answerable"]["mrr"] is None
    assert "Failed questions" in render_markdown(run.report)


def test_an_index_change_during_the_run_makes_it_inconsistent(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api)
    ctx.all_hit(0.9, 0.8, 0.7)
    original = ctx.index.search

    async def search_then_change(name: str, vector: Any, **kwargs: Any) -> Any:
        found = await original(name, vector, **kwargs)
        ctx.index.info_override = CollectionInfo(
            name=name,
            dimensions=DIMS,
            distance="cosine",
            metadata=ctx.index.metadata,
            points_count=999,  # someone re-indexed meanwhile
            indexed_vectors_count=999,
            status="green",
        )
        return found

    ctx.index.search = search_then_change  # type: ignore[method-assign]
    loaded = dataset(question("a", FACTUAL, "factual", gold(ctx.world.chunks[0], 3)))
    run = evaluate(ctx, loaded)
    consistency = run.report["consistency"]
    assert not consistency["index_unchanged"]
    assert (consistency["index_before"]["points_count"], consistency["index_after"]["points_count"]) == (
        3,
        999,
    )
    assert "The index changed during this run" in render_markdown(run.report)
    comparison = compare_reports(run.report, run.report)
    assert not comparison["comparable"]


# --- Prerequisites: nothing runs, nothing is activated ------------------------------------------------


def test_an_evaluator_without_access_to_the_agent_is_refused_before_any_query(
    make_api: Callable[..., ApiHelper],
) -> None:
    ctx = make_ctx(make_api)
    ctx.all_hit(0.9)
    loaded = dataset(question("a", FACTUAL, "factual", gold(ctx.world.chunks[0], 3)))
    with pytest.raises(EvaluationPrerequisiteError, match="may not use this agent"):
        evaluate(ctx, loaded, user=evaluator(ctx, "member"))
    assert ctx.events() == [] and ctx.service.queries == []


def test_missing_prerequisites_are_all_reported(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api, RETRIEVAL_AUDIT_HMAC_KEY=None)
    loaded = dataset(question("a", FACTUAL, "factual", gold(ctx.world.chunks[0], 3)))
    with pytest.raises(EvaluationPrerequisiteError) as caught:
        evaluate(ctx, loaded, ready=False)
    assert any("RETRIEVAL_AUDIT_HMAC_KEY" in p for p in caught.value.problems)
    assert any("not ready" in p for p in caught.value.problems)
    assert ctx.events() == [] and ctx.service.queries == []


def test_invalid_options_and_remote_databases_are_refused(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api)
    loaded = dataset(question("a", FACTUAL, "factual", gold(ctx.world.chunks[0], 3)))
    with pytest.raises(EvaluationPrerequisiteError, match="at most the retrieval limit"):
        evaluate(ctx, loaded, k_values=(1, 5), limit=3)
    remote = ctx.api.app.state.settings.model_copy(
        update={"DATABASE_URL": SecretStr("postgresql+asyncpg://u:p@ep-x.eu-central-1.aws.neon.tech/db")}
    )
    with pytest.raises(EvaluationPrerequisiteError, match="local only"):
        evaluate(ctx, loaded, settings=remote)
    assert ctx.events() == []


def test_the_evaluator_is_loaded_with_real_roles_only_when_active(make_api: Callable[..., ApiHelper]) -> None:
    ctx = make_ctx(make_api)
    user = evaluator(ctx, "coach")
    assert user is not None and "coach" in user.roles and user.permissions
    assert evaluator(ctx, "coach", is_active=False) is None
    db = ctx.api.app.state.database
    assert ctx.api.client.portal.call(load_evaluator, db.session_factory, "nobody@example.com") is None  # type: ignore[union-attr]
