"""Stage 3.6 chunking and embedding endpoints over HTTP on the local test database.

Workers run in-process on the app's event loop (extraction with the in-process sandbox stand-in,
embedding with the deterministic fake provider): no child process, no network, no Qdrant.
"""

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.integrations.llm.fake import FakeEmbeddingProvider
from app.integrations.storage.local import LocalFileStorage
from app.modules.chunking.worker import ChunkingWorker
from app.modules.embeddings.worker import EmbeddingWorker
from tests.helpers import ApiHelper
from tests.integration.test_knowledge_extraction_api import (
    API,
    approved_version,
    audit_actions,
    ok,
    run_worker,
    token,
)

pytestmark = pytest.mark.postgres

TEXT = (
    "OWNER FAQ\n\n"
    + " ".join(f"Answer {i} explains one common owner question in plain words." for i in range(30))
    + "\n"
).encode()
SMALL_CHUNKS = {
    "CHUNK_TARGET_TOKENS": 60,
    "CHUNK_MAX_TOKENS": 80,
    "CHUNK_MIN_TOKENS": 30,
    "CHUNK_OVERLAP_TOKENS": 20,
    "CHUNK_MAX_OVERLAP_RATIO": 0.3,
    "CHUNK_PARENT_MAX_TOKENS": 400,
}


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    return tmp_path / "storage"


@pytest.fixture
def capi(make_api: Callable[..., ApiHelper], storage_root: Path) -> ApiHelper:
    return make_api(
        STORAGE_LOCAL_ROOT=str(storage_root),
        UPLOAD_MAX_BYTES=64 * 1024,
        EMBEDDING_PROVIDER="fake",
        EMBEDDING_DIMENSIONS=16,
        **SMALL_CHUNKS,
    )


def run_chunker(api: ApiHelper, root: Path) -> Any:
    async def _run() -> Any:
        worker = ChunkingWorker(
            api.app.state.database.session_factory, LocalFileStorage(root), worker_id="api-chunker"
        )
        return await worker.run_once()

    return api.client.portal.call(_run)  # type: ignore[union-attr]


def run_embedder(api: ApiHelper) -> Any:
    async def _run() -> Any:
        worker = EmbeddingWorker(
            api.app.state.database.session_factory,
            lambda: FakeEmbeddingProvider(dimensions=16),
            worker_id="api-embedder",
        )
        return await worker.run_once()

    return api.client.portal.call(_run)  # type: ignore[union-attr]


def extracted(api: ApiHelper, root: Path) -> dict[str, str]:
    admin, owner = token(api, "admin"), token(api, "owner")
    source_id, doc_id, version_id = approved_version(api, admin, owner, TEXT)
    ok(api.send("POST", f"{API}/documents/{doc_id}/versions/{version_id}/extractions", admin), 201)
    assert run_worker(api, root) is not None
    return {"admin": admin, "owner": owner, "source": source_id, "doc": doc_id, "version": version_id}


def chunking_path(ctx: dict[str, str]) -> str:
    return f"{API}/documents/{ctx['doc']}/versions/{ctx['version']}/chunking-jobs"


def test_full_flow_chunk_embed_and_inspect(capi: ApiHelper, storage_root: Path) -> None:
    ctx = extracted(capi, storage_root)
    admin = ctx["admin"]
    job = ok(capi.send("POST", chunking_path(ctx), admin, json={"embed": True}), 201)
    assert (job["job_type"], job["status"], job["version_id"]) == ("chunking", "queued", ctx["version"])
    assert job["parameters"]["config"]["target_tokens"] == 60  # snapshot of the settings
    assert "worker_id" not in job and "lease_expires_at" not in job

    assert run_chunker(capi, storage_root) == uuid.UUID(job["id"])
    job = ok(capi.get(f"{API}/chunking-jobs/{job['id']}", admin))
    assert job["status"] == "succeeded"
    events = ok(capi.get(f"{API}/chunking-jobs/{job['id']}/events", admin))
    assert [e["to_status"] for e in events] == ["queued", "running", "succeeded"]
    assert ok(capi.get(f"{API}/chunking-jobs", admin, params={"version_id": ctx["version"]}))["total"] == 1

    runs = ok(capi.get(f"{API}/chunking-runs", admin, params={"version_id": ctx["version"]}))
    assert runs["total"] == 1
    run = runs["items"][0]
    assert run["status"] == "current" and run["tokenizer"] == "tiktoken/cl100k_base"
    assert run["id"] == job["result_summary"]["chunking_run_id"]
    assert ok(capi.get(f"{API}/chunking-runs/{run['id']}", admin))["config_hash"] == run["config_hash"]
    assert ok(capi.get(f"{API}/chunking-runs", admin, params={"status": "superseded"}))["total"] == 0

    chunks = ok(capi.get(f"{API}/chunking-runs/{run['id']}/chunks", admin, params={"page_size": 2}))
    assert chunks["total"] == run["chunk_count"] and len(chunks["items"]) == 2
    first = chunks["items"][0]
    assert first["chunk_index"] == 0 and first["heading_path"] == ["OWNER FAQ"]
    assert first["indexing_status"] == "pending" and "qdrant_point_id" not in first

    (embedding_job,) = ok(capi.get(f"{API}/embedding-jobs", admin))["items"]  # queued by embed=true
    assert run_embedder(capi) == uuid.UUID(embedding_job["id"])
    embedding_runs = ok(capi.get(f"{API}/embedding-runs", admin, params={"version_id": ctx["version"]}))
    assert embedding_runs["total"] == 1
    erun = embedding_runs["items"][0]
    assert (erun["provider"], erun["dimensions"], erun["chunk_count"]) == (
        "fake",
        16,
        run["embeddable_count"],
    )
    assert (erun["normalization"], erun["tokenizer"], erun["model_revision"]) == (
        "l2",
        "tiktoken/cl100k_base",
        None,
    )
    assert "vector" not in str(erun).replace("vector_", "")  # vectors are never returned
    assert ok(capi.get(f"{API}/embedding-runs/{erun['id']}", admin))["space_key"] == erun["space_key"]

    actions = audit_actions(capi, ctx["version"])
    for action in ("chunking.completed", "embedding.completed"):
        assert action in actions
    assert audit_actions(capi, job["id"]) == ["chunking_job.created"]  # job actions: on the job
    version = ok(capi.get(f"{API}/documents/{ctx['doc']}/versions/{ctx['version']}", admin))
    assert version["status"] == "approved"  # chunking and embedding never advance the lifecycle


def test_read_only_and_anonymous_callers_are_refused(capi: ApiHelper, storage_root: Path) -> None:
    ctx = extracted(capi, storage_root)
    ok(capi.send("POST", chunking_path(ctx), ctx["admin"]), 201)
    run_chunker(capi, storage_root)
    run_id = ok(capi.get(f"{API}/chunking-runs", ctx["admin"]))["items"][0]["id"]
    member = token(capi, "member")  # knowledge.read only
    routes = [
        ("POST", chunking_path(ctx)),
        ("GET", f"{API}/chunking-jobs"),
        ("GET", f"{API}/chunking-runs"),
        ("GET", f"{API}/chunking-runs/{run_id}"),
        ("GET", f"{API}/chunking-runs/{run_id}/chunks"),
        ("POST", f"{API}/chunking-runs/{run_id}/embedding-jobs"),
        ("GET", f"{API}/embedding-jobs"),
        ("GET", f"{API}/embedding-runs"),
    ]
    for method, path in routes:
        assert capi.send(method, path, member).status_code == 403, path
        assert capi.client.request(method, path).status_code == 401, path


def test_conflicts_strict_bodies_and_job_actions(capi: ApiHelper, storage_root: Path) -> None:
    admin, owner = token(capi, "admin"), token(capi, "owner")
    _, doc_id, version_id = approved_version(capi, admin, owner, TEXT)
    ctx = {"doc": doc_id, "version": version_id}
    response = capi.send("POST", chunking_path(ctx), admin)
    assert response.status_code == 409  # nothing extracted yet
    ok(capi.send("POST", f"{API}/documents/{doc_id}/versions/{version_id}/extractions", admin), 201)
    run_worker(capi, storage_root)

    assert capi.send("POST", chunking_path(ctx), admin, json={"target_tokens": 5}).status_code == 422
    assert capi.send("POST", chunking_path(ctx), admin, json={"priority": -1}).status_code == 422
    job = ok(capi.send("POST", chunking_path(ctx), admin, json={"start": False}), 201)
    assert job["status"] == "pending"
    assert capi.send("POST", chunking_path(ctx), admin).status_code == 409  # one active job
    assert capi.send("POST", f"{API}/chunking-jobs/{job['id']}/explode", admin).status_code == 422
    assert ok(capi.send("POST", f"{API}/chunking-jobs/{job['id']}/start", admin))["status"] == "queued"
    assert ok(capi.send("POST", f"{API}/chunking-jobs/{job['id']}/cancel", admin))["status"] == "cancelled"
    assert audit_actions(capi, job["id"]) == [
        "chunking_job.created",
        "chunking_job.start",
        "chunking_job.cancel",
    ]

    missing = uuid.uuid4()
    for path in (
        f"{API}/chunking-jobs/{missing}",
        f"{API}/chunking-runs/{missing}",
        f"{API}/chunking-runs/{missing}/chunks",
        f"{API}/embedding-jobs/{missing}",
        f"{API}/embedding-runs/{missing}",
    ):
        assert capi.get(path, admin).status_code == 404, path
    assert capi.send("POST", f"{API}/chunking-runs/{missing}/embedding-jobs", admin).status_code == 404
    # An extraction job id is not a chunking job.
    extraction_job = ok(capi.get(f"{API}/extraction-jobs", admin))["items"][0]["id"]
    assert capi.get(f"{API}/chunking-jobs/{extraction_job}", admin).status_code == 404


def test_embedding_is_refused_without_a_configured_provider(
    make_api: Callable[..., ApiHelper], storage_root: Path
) -> None:
    api = make_api(STORAGE_LOCAL_ROOT=str(storage_root), UPLOAD_MAX_BYTES=64 * 1024, **SMALL_CHUNKS)
    ctx = extracted(api, storage_root)
    ok(api.send("POST", chunking_path(ctx), ctx["admin"]), 201)
    run_chunker(api, storage_root)
    run_id = ok(api.get(f"{API}/chunking-runs", ctx["admin"]))["items"][0]["id"]
    response = api.send("POST", f"{API}/chunking-runs/{run_id}/embedding-jobs", ctx["admin"])
    assert response.status_code == 409
    assert ok(api.get(f"{API}/embedding-jobs", ctx["admin"]))["total"] == 0
