"""Stage 3.7 indexing endpoints over HTTP on the local test database and the local Qdrant.

Workers run in-process on the app's event loop (fake 16-dimension embeddings). Collections use a
per-test ``test_kms_api_<hex>`` prefix and are deleted afterwards.
"""

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from app.integrations.qdrant.index import QdrantVectorIndex
from app.modules.indexing.worker import CleanupWorker, IndexingLimits, IndexingWorker, ReconcileWorker
from tests.helpers import ApiHelper
from tests.integration.test_knowledge_chunking_api import (
    SMALL_CHUNKS,
    chunking_path,
    extracted,
    run_chunker,
    run_embedder,
)
from tests.integration.test_knowledge_extraction_api import API, audit_actions, ok, token

pytestmark = [pytest.mark.postgres, pytest.mark.qdrant]


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    return tmp_path / "storage"


@pytest.fixture
def prefix() -> str:
    return f"test_kms_api_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def iapi(make_api: Callable[..., ApiHelper], storage_root: Path, prefix: str) -> Iterator[ApiHelper]:
    api = make_api(
        STORAGE_LOCAL_ROOT=str(storage_root),
        UPLOAD_MAX_BYTES=64 * 1024,
        EMBEDDING_PROVIDER="fake",
        EMBEDDING_DIMENSIONS=16,
        QDRANT_COLLECTION_PREFIX=prefix,
        **SMALL_CHUNKS,
    )
    try:
        yield api
    finally:

        async def _drop() -> None:
            client = api.app.state.qdrant.client
            for collection in (await client.get_collections()).collections:
                if collection.name.startswith(prefix + "_"):
                    await client.delete_collection(collection.name)

        api.client.portal.call(_drop)  # type: ignore[union-attr]


def run_indexer(api: ApiHelper, prefix: str, cls: type = IndexingWorker) -> Any:
    async def _run() -> Any:
        worker = cls(
            api.app.state.database.session_factory,
            QdrantVectorIndex(api.app.state.qdrant.client),
            limits=IndexingLimits(batch_size=4, collection_prefix=prefix),
            worker_id="api-indexer",
        )
        return await worker.run_once()

    return api.client.portal.call(_run)  # type: ignore[union-attr]


def embedded(api: ApiHelper, root: Path) -> dict[str, str]:
    ctx = extracted(api, root)
    ok(api.send("POST", chunking_path(ctx), ctx["admin"], json={"embed": True}), 201)
    assert run_chunker(api, root) is not None
    assert run_embedder(api) is not None
    (erun,) = ok(api.get(f"{API}/embedding-runs", ctx["admin"], params={"version_id": ctx["version"]}))[
        "items"
    ]
    return ctx | {"erun": erun["id"]}


def indexed(api: ApiHelper, root: Path, prefix: str) -> dict[str, str]:
    ctx = embedded(api, root)
    job = ok(api.send("POST", f"{API}/embedding-runs/{ctx['erun']}/indexing-jobs", ctx["admin"]), 201)
    assert run_indexer(api, prefix) == uuid.UUID(job["id"])
    job = ok(api.get(f"{API}/indexing-jobs/{job['id']}", ctx["admin"]))
    assert job["status"] == "succeeded", job
    return ctx | {"job": job["id"], "run": job["result_summary"]["indexing_run_id"]}


def test_index_inspect_and_activate(iapi: ApiHelper, storage_root: Path, prefix: str) -> None:
    ctx = embedded(iapi, storage_root)
    admin, owner = ctx["admin"], ctx["owner"]
    job = ok(iapi.send("POST", f"{API}/embedding-runs/{ctx['erun']}/indexing-jobs", admin), 201)
    assert (job["job_type"], job["status"], job["version_id"]) == ("indexing", "queued", ctx["version"])
    assert job["parameters"] == {"embedding_run_id": ctx["erun"]}
    assert "worker_id" not in job
    assert run_indexer(iapi, prefix) == uuid.UUID(job["id"])
    job = ok(iapi.get(f"{API}/indexing-jobs/{job['id']}", admin))
    assert job["status"] == "succeeded"
    events = ok(iapi.get(f"{API}/indexing-jobs/{job['id']}/events", admin))
    assert events[0]["to_status"] == "queued" and events[-1]["to_status"] == "succeeded"
    assert ok(iapi.get(f"{API}/indexing-jobs", admin, params={"version_id": ctx["version"]}))["total"] == 1

    runs = ok(iapi.get(f"{API}/indexing-runs", admin, params={"version_id": ctx["version"]}))
    (run,) = runs["items"]
    assert run["status"] == "verified" and run["point_count"] == run["verified_count"] > 0
    assert ok(iapi.get(f"{API}/indexing-runs/{run['id']}", admin))["id"] == run["id"]
    assert ok(iapi.get(f"{API}/indexing-runs", admin, params={"status": "superseded"}))["total"] == 0

    (collection,) = ok(iapi.get(f"{API}/vector-collections", admin))["items"]
    assert collection["id"] == run["collection_id"] and collection["name"].startswith(prefix + "_")
    assert (collection["dimensions"], collection["distance"]) == (16, "cosine")
    assert ok(iapi.get(f"{API}/vector-collections/{collection['id']}", admin))["name"] == collection["name"]
    stats = ok(iapi.get(f"{API}/vector-collections/{collection['id']}/stats", admin))
    assert stats["exists"] is True and stats["points_count"] == stats["expected_points"] == run["point_count"]
    assert stats["verified_runs"] == 1
    for body in (run, collection, stats, job):  # vectors and payloads are never returned
        assert "vector" not in str(body).replace("vector_", "").replace("vectors_count", "")

    version_path = f"{API}/documents/{ctx['doc']}/versions/{ctx['version']}"
    assert ok(iapi.get(version_path, admin))["status"] == "indexed"  # never activated by indexing
    assert iapi.send("POST", f"{version_path}/activate", admin).status_code == 403  # admin lacks approve
    activated = ok(iapi.send("POST", f"{version_path}/activate", owner))
    assert (activated["version_status"], activated["current_version_id"]) == ("active", ctx["version"])
    assert "indexing.completed" in audit_actions(iapi, ctx["version"])
    assert audit_actions(iapi, job["id"]) == ["indexing_job.created"]


def test_cleanup_and_reconcile_need_the_right_rights(
    iapi: ApiHelper, storage_root: Path, prefix: str
) -> None:
    ctx = indexed(iapi, storage_root, prefix)
    admin, owner = ctx["admin"], ctx["owner"]
    cleanup = f"{API}/indexing-runs/{ctx['run']}/cleanup-jobs"
    assert iapi.send("POST", cleanup, admin).status_code == 403  # deleting points needs approve
    assert iapi.send("POST", cleanup, owner).status_code == 409  # the run serves the version

    collection_id = ok(iapi.get(f"{API}/indexing-runs/{ctx['run']}", admin))["collection_id"]
    reconcile = f"{API}/vector-collections/{collection_id}/reconcile-jobs"
    assert iapi.send("POST", reconcile, admin, json={"delete_unexpected": True}).status_code == 403
    job = ok(iapi.send("POST", reconcile, admin, json={"repair": True}), 201)
    assert job["collection_id"] == collection_id and job["parameters"]["repair"] is True
    assert iapi.send("POST", reconcile, admin).status_code == 409  # one active job per collection
    assert run_indexer(iapi, prefix, ReconcileWorker) == uuid.UUID(job["id"])
    job = ok(iapi.get(f"{API}/reconcile-jobs/{job['id']}", admin))
    assert job["status"] == "succeeded"
    assert (job["result_summary"]["missing"], job["result_summary"]["unexpected"]) == (0, 0)
    reconciled = ok(iapi.get(f"{API}/vector-collections/{collection_id}", admin))
    assert reconciled["last_reconciled_at"] is not None and reconciled["reconcile_summary"]["missing"] == 0

    pending = ok(iapi.send("POST", reconcile, owner, json={"delete_unexpected": True, "start": False}), 201)
    assert iapi.send("POST", f"{API}/reconcile-jobs/{pending['id']}/start", admin).status_code == 403
    assert (
        ok(iapi.send("POST", f"{API}/reconcile-jobs/{pending['id']}/cancel", admin))["status"] == "cancelled"
    )
    assert run_indexer(iapi, prefix, CleanupWorker) is None  # nothing queued


def test_read_only_and_anonymous_callers_are_refused(
    iapi: ApiHelper, storage_root: Path, prefix: str
) -> None:
    ctx = indexed(iapi, storage_root, prefix)
    member = token(iapi, "member")  # knowledge.read only
    run_id = ctx["run"]
    collection_id = ok(iapi.get(f"{API}/indexing-runs/{run_id}", ctx["admin"]))["collection_id"]
    routes = [
        ("POST", f"{API}/embedding-runs/{ctx['erun']}/indexing-jobs"),
        ("POST", f"{API}/indexing-runs/{run_id}/cleanup-jobs"),
        ("POST", f"{API}/vector-collections/{collection_id}/reconcile-jobs"),
        ("POST", f"{API}/documents/{ctx['doc']}/versions/{ctx['version']}/activate"),
        ("GET", f"{API}/indexing-jobs"),
        ("GET", f"{API}/indexing-jobs/{ctx['job']}"),
        ("GET", f"{API}/cleanup-jobs"),
        ("GET", f"{API}/reconcile-jobs"),
        ("GET", f"{API}/indexing-runs"),
        ("GET", f"{API}/indexing-runs/{run_id}"),
        ("GET", f"{API}/vector-collections"),
        ("GET", f"{API}/vector-collections/{collection_id}"),
        ("GET", f"{API}/vector-collections/{collection_id}/stats"),
    ]
    for method, path in routes:
        assert iapi.send(method, path, member).status_code == 403, path
        assert iapi.client.request(method, path).status_code == 401, path


def test_strict_bodies_missing_rows_and_conflicts(iapi: ApiHelper, storage_root: Path, prefix: str) -> None:
    ctx = embedded(iapi, storage_root)
    admin = ctx["admin"]
    path = f"{API}/embedding-runs/{ctx['erun']}/indexing-jobs"
    for body in (
        {"collection": "dsh_kms_other"},
        {"collection_name": "x"},
        {"priority": -1},
        {"vectors": []},
    ):
        assert iapi.send("POST", path, admin, json=body).status_code == 422, body
    job = ok(iapi.send("POST", path, admin, json={"start": False}), 201)
    assert job["status"] == "pending"
    assert iapi.send("POST", path, admin).status_code == 409  # one active indexing job per version
    assert iapi.send("POST", f"{API}/indexing-jobs/{job['id']}/explode", admin).status_code == 422
    assert ok(iapi.send("POST", f"{API}/indexing-jobs/{job['id']}/cancel", admin))["status"] == "cancelled"

    version_path = f"{API}/documents/{ctx['doc']}/versions/{ctx['version']}"
    assert iapi.send("POST", f"{version_path}/activate", ctx["owner"]).status_code == 409  # not indexed

    missing = uuid.uuid4()
    for get_path in (
        f"{API}/indexing-jobs/{missing}",
        f"{API}/cleanup-jobs/{missing}",
        f"{API}/reconcile-jobs/{missing}",
        f"{API}/indexing-runs/{missing}",
        f"{API}/vector-collections/{missing}",
        f"{API}/vector-collections/{missing}/stats",
    ):
        assert iapi.get(get_path, admin).status_code == 404, get_path
    for post_path in (
        f"{API}/embedding-runs/{missing}/indexing-jobs",
        f"{API}/vector-collections/{missing}/reconcile-jobs",
    ):
        assert iapi.send("POST", post_path, admin).status_code == 404, post_path
    assert iapi.send("POST", f"{API}/indexing-runs/{missing}/cleanup-jobs", ctx["owner"]).status_code == 404
    # A chunking job id is not an indexing job.
    chunking_job = ok(iapi.get(f"{API}/chunking-jobs", admin))["items"][0]["id"]
    assert iapi.get(f"{API}/indexing-jobs/{chunking_job}", admin).status_code == 404


def test_the_index_flag_chains_indexing_after_embedding(
    iapi: ApiHelper, storage_root: Path, prefix: str
) -> None:
    ctx = extracted(iapi, storage_root)
    admin = ctx["admin"]
    assert (
        iapi.send("POST", chunking_path(ctx), admin, json={"index": True}).status_code == 422
    )  # needs embed
    ok(iapi.send("POST", chunking_path(ctx), admin, json={"embed": True, "index": True}), 201)
    run_chunker(iapi, storage_root)
    run_embedder(iapi)
    (job,) = ok(iapi.get(f"{API}/indexing-jobs", admin))["items"]
    assert job["status"] == "queued"
    assert run_indexer(iapi, prefix) == uuid.UUID(job["id"])
    assert ok(iapi.get(f"{API}/indexing-jobs/{job['id']}", admin))["status"] == "succeeded"
