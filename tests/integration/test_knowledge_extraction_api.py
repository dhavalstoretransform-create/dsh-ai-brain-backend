"""Stage 3.5 extraction endpoints over HTTP on the local test database.

Uploads go to a per-test temporary storage root. The worker is run in-process on the app's
event loop with the in-process sandbox stand-in (no child process, no network).
"""

import hashlib
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.integrations.storage.local import LocalFileStorage
from app.modules.extraction.worker import ExtractionWorker
from app.modules.knowledge.url_validation import UrlValidator
from tests.crawl_helpers import FakeDns
from tests.extraction_files import inprocess
from tests.helpers import ApiHelper

pytestmark = pytest.mark.postgres

API = "/api/v1/knowledge"
TEXT = b"Owner FAQ.\n\nAnswers to the most common owner questions, in plain words for everyone."


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    return tmp_path / "storage"


@pytest.fixture
def xapi(make_api: Callable[..., ApiHelper], storage_root: Path) -> ApiHelper:
    return make_api(STORAGE_LOCAL_ROOT=str(storage_root), UPLOAD_MAX_BYTES=64 * 1024)


def token(api: ApiHelper, role: str) -> str:
    email = f"{role}-{uuid.uuid4().hex[:6]}@example.com"
    api.create_user(email, roles=[role])
    return api.login_token(email)


def ok(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    return response.json()


def approved_version(api: ApiHelper, admin: str, owner: str, data: bytes = TEXT) -> tuple[str, str, str]:
    source = ok(
        api.send(
            "POST",
            f"{API}/sources",
            admin,
            json={
                "name": f"Docs {uuid.uuid4().hex[:6]}",
                "source_type": "document",
                "trust_level": "official",
                "ingestion_method": "manual_upload",
            },
        ),
        201,
    )
    document = ok(
        api.send(
            "POST",
            f"{API}/documents",
            admin,
            json={"source_id": source["id"], "title": "Owner FAQ", "document_type": "guide"},
        ),
        201,
    )
    upload = api.client.post(
        f"{API}/documents/{document['id']}/upload",
        content=data,
        headers={
            "Authorization": f"Bearer {admin}",
            "Content-Type": "application/octet-stream",
            "X-Filename": "faq.txt",
        },
    )
    version = ok(upload, 201)["version"]
    base = f"{API}/documents/{document['id']}/versions/{version['id']}"
    ok(api.send("POST", f"{base}/submit", admin, json={}))
    ok(api.send("POST", f"{base}/decision", owner, json={"decision": "approved"}))
    return source["id"], document["id"], version["id"]


def run_worker(api: ApiHelper, root: Path) -> Any:
    async def _run() -> Any:
        worker = ExtractionWorker(
            api.app.state.database.session_factory,
            LocalFileStorage(root),
            UrlValidator(FakeDns()),
            worker_id="api-test-worker",
            run_sandbox=inprocess,
        )
        return await worker.run_once()

    return api.client.portal.call(_run)  # type: ignore[union-attr]


def audit_actions(api: ApiHelper, entity_id: str) -> list[str]:
    from sqlalchemy import text

    async def _rows(session: Any) -> list[str]:
        rows = await session.execute(
            text("SELECT action FROM knowledge_audit_logs WHERE entity_id = :id ORDER BY created_at, id"),
            {"id": entity_id},
        )
        return [r[0] for r in rows.all()]

    return api.run(_rows)


@pytest.fixture
def ctx(xapi: ApiHelper) -> dict[str, str]:
    admin, owner = token(xapi, "admin"), token(xapi, "owner")
    source_id, doc_id, version_id = approved_version(xapi, admin, owner)
    return {"admin": admin, "owner": owner, "source": source_id, "doc": doc_id, "version": version_id}


def request_path(ctx: dict[str, str]) -> str:
    return f"{API}/documents/{ctx['doc']}/versions/{ctx['version']}/extractions"


FORBIDDEN_KEYS = ("storage_key", "raw_text_key", "normalized_text_key", "metadata_key", "storage_provider")


def test_full_flow_request_run_list_and_download(
    xapi: ApiHelper, ctx: dict[str, str], storage_root: Path
) -> None:
    admin = ctx["admin"]
    job = ok(xapi.send("POST", request_path(ctx), admin), 201)
    assert (job["status"], job["input_kind"], job["version_id"]) == (
        "queued",
        "document_version",
        ctx["version"],
    )
    assert "worker_id" not in job and "parameters" not in job

    assert run_worker(xapi, storage_root) == uuid.UUID(job["id"])
    job = ok(xapi.get(f"{API}/extraction-jobs/{job['id']}", admin))
    assert job["status"] == "succeeded"
    events = ok(xapi.get(f"{API}/extraction-jobs/{job['id']}/events", admin))
    assert [(e["event_type"], e["to_status"]) for e in events] == [
        ("created", "queued"),
        ("status_changed", "running"),
        ("status_changed", "succeeded"),
    ]

    page = ok(xapi.get(f"{API}/extractions", admin, params={"version_id": ctx["version"]}))
    assert page["total"] == 1
    item = page["items"][0]
    assert item["status"] == "succeeded" and item["input_sha256"] == hashlib.sha256(TEXT).hexdigest()
    assert item["metadata"] == {"encoding": "utf-8"}
    for key in FORBIDDEN_KEYS:
        assert key not in item
    assert str(storage_root) not in str(page) and "extractions/" not in str(page)
    assert ok(xapi.get(f"{API}/extractions/{item['id']}", admin))["id"] == item["id"]

    response = xapi.get(f"{API}/extractions/{item['id']}/output", admin)
    assert response.status_code == 200
    assert response.text == (
        "Owner FAQ.\n\nAnswers to the most common owner questions, in plain words for everyone.\n"
    )
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["cache-control"] == "no-store"
    assert "sandbox" in response.headers["content-security-policy"]
    assert response.headers["x-content-sha256"] == item["normalized_text_sha256"]
    raw = xapi.get(f"{API}/extractions/{item['id']}/output", admin, params={"kind": "raw"})
    assert raw.headers["x-content-sha256"] == item["raw_text_sha256"]
    meta = xapi.get(f"{API}/extractions/{item['id']}/output", admin, params={"kind": "metadata"})
    assert meta.headers["content-type"].startswith("application/json")
    assert meta.json()["provenance"]["version_id"] == ctx["version"]
    assert audit_actions(xapi, ctx["version"]).count("extraction.output_downloaded") == 3
    assert (
        xapi.get(f"{API}/extractions/{item['id']}/output", admin, params={"kind": "../x"}).status_code == 422
    )


def test_tampered_output_is_never_served(xapi: ApiHelper, ctx: dict[str, str], storage_root: Path) -> None:
    ok(xapi.send("POST", request_path(ctx), ctx["admin"]), 201)
    run_worker(xapi, storage_root)
    item = ok(xapi.get(f"{API}/extractions", ctx["admin"]))["items"][0]
    for path in (storage_root / "extractions").rglob("*.txt"):
        path.write_bytes(b"tampered")
    response = xapi.get(f"{API}/extractions/{item['id']}/output", ctx["admin"])
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "file_integrity_error"
    assert "tampered" not in response.text
    assert "extraction.integrity_failed" in audit_actions(xapi, ctx["version"])


def test_repeated_submission_conflicts_and_job_actions(xapi: ApiHelper, ctx: dict[str, str]) -> None:
    admin = ctx["admin"]
    job = ok(xapi.send("POST", request_path(ctx), admin, json={"start": False}), 201)
    assert job["status"] == "pending"
    assert xapi.send("POST", request_path(ctx), admin).status_code == 409
    job = ok(xapi.send("POST", f"{API}/extraction-jobs/{job['id']}/start", admin))
    assert job["status"] == "queued"
    assert xapi.send("POST", f"{API}/extraction-jobs/{job['id']}/retry", admin).status_code == 409
    job = ok(xapi.send("POST", f"{API}/extraction-jobs/{job['id']}/cancel", admin))
    assert job["status"] == "cancelled"
    assert xapi.send("POST", f"{API}/extraction-jobs/{job['id']}/start", admin).status_code == 409
    assert xapi.send("POST", f"{API}/extraction-jobs/{job['id']}/explode", admin).status_code == 422
    # After cancellation a new request is accepted again.
    ok(xapi.send("POST", request_path(ctx), admin), 201)
    jobs = ok(xapi.get(f"{API}/extraction-jobs", admin, params={"version_id": ctx["version"]}))
    assert jobs["total"] == 2
    assert {"extraction_job.created", "extraction_job.start", "extraction_job.cancel"} <= set(
        audit_actions(xapi, job["id"])
    )


def test_unknown_and_unapproved_inputs(xapi: ApiHelper, ctx: dict[str, str]) -> None:
    admin = ctx["admin"]
    missing = f"{API}/documents/{ctx['doc']}/versions/{uuid.uuid4()}/extractions"
    assert xapi.send("POST", missing, admin).status_code == 404
    other_source, other_doc, other_version = approved_version(xapi, admin, ctx["owner"], TEXT + b" v2")
    crossed = f"{API}/documents/{ctx['doc']}/versions/{other_version}/extractions"
    assert xapi.send("POST", crossed, admin).status_code == 404
    page = f"{API}/sources/{ctx['source']}/crawl-pages/{uuid.uuid4()}/extractions"
    assert xapi.send("POST", page, admin).status_code == 404
    assert xapi.get(f"{API}/extraction-jobs/{uuid.uuid4()}", admin).status_code == 404
    assert xapi.get(f"{API}/extractions/{uuid.uuid4()}", admin).status_code == 404
    del other_source, other_doc


def test_unapproved_version_is_refused(xapi: ApiHelper) -> None:
    admin = token(xapi, "admin")
    source = ok(
        xapi.send(
            "POST",
            f"{API}/sources",
            admin,
            json={
                "name": "S",
                "source_type": "document",
                "trust_level": "official",
                "ingestion_method": "manual_upload",
            },
        ),
        201,
    )
    document = ok(
        xapi.send(
            "POST",
            f"{API}/documents",
            admin,
            json={"source_id": source["id"], "title": "D", "document_type": "guide"},
        ),
        201,
    )
    version = ok(
        xapi.client.post(
            f"{API}/documents/{document['id']}/upload",
            content=TEXT,
            headers={"Authorization": f"Bearer {admin}", "Content-Type": "text/plain", "X-Filename": "a.txt"},
        ),
        201,
    )["version"]
    path = f"{API}/documents/{document['id']}/versions/{version['id']}/extractions"
    response = xapi.send("POST", path, admin)
    assert response.status_code == 409 and "approved" in response.text


@pytest.mark.parametrize("role", ["member", "coach"])
def test_read_only_roles_are_refused_everywhere(xapi: ApiHelper, ctx: dict[str, str], role: str) -> None:
    reader = token(xapi, role)
    some = uuid.uuid4()
    calls = [
        ("POST", request_path(ctx)),
        ("POST", f"{API}/sources/{ctx['source']}/crawl-pages/{some}/extractions"),
        ("GET", f"{API}/extraction-jobs"),
        ("GET", f"{API}/extraction-jobs/{some}"),
        ("GET", f"{API}/extraction-jobs/{some}/events"),
        ("POST", f"{API}/extraction-jobs/{some}/cancel"),
        ("GET", f"{API}/extractions"),
        ("GET", f"{API}/extractions/{some}"),
        ("GET", f"{API}/extractions/{some}/output"),
    ]
    for method, path in calls:
        assert xapi.send(method, path, reader).status_code == 403, (method, path)
        assert xapi.client.request(method, path).status_code == 401, (method, path)


def test_request_body_is_strict(xapi: ApiHelper, ctx: dict[str, str]) -> None:
    response = xapi.send("POST", request_path(ctx), ctx["admin"], json={"start": True, "force": True})
    assert response.status_code == 422
    response = xapi.send("POST", request_path(ctx), ctx["admin"], json={"priority": -1})
    assert response.status_code == 422
