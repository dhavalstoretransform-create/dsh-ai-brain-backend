"""Stage 3.4 crawl configuration and crawl job endpoints (local test database; no network)."""

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from tests.helpers import ApiHelper

pytestmark = pytest.mark.postgres

SOURCES = "/api/v1/knowledge/sources"
JOBS = "/api/v1/knowledge/crawl-jobs"


def _token(api: ApiHelper, role: str) -> str:
    email = f"{role}-{uuid.uuid4().hex[:6]}@example.com"
    api.create_user(email, roles=[role])
    return api.login_token(email)


def _website(api: ApiHelper, token: str, url: str = "https://example.com/", **overrides: Any) -> str:
    body = {
        "name": f"Site {uuid.uuid4().hex[:6]}",
        "source_type": "website",
        "base_url": url,
        "trust_level": "official",
        "ingestion_method": "web_crawl",
        **overrides,
    }
    response = api.send("POST", SOURCES, token, json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _set_status(api: ApiHelper, token: str, source_id: str, *statuses: str) -> None:
    for target in statuses:
        etag = api.get(f"{SOURCES}/{source_id}", token).headers["ETag"]
        response = api.client.post(
            f"{SOURCES}/{source_id}/status",
            json={"status": target, "reason": "reviewed"},
            headers={"Authorization": f"Bearer {token}", "If-Match": etag},
        )
        assert response.status_code == 200, response.text


def _config(api: ApiHelper, token: str, source_id: str, **body: Any) -> Any:
    return api.send("PUT", f"{SOURCES}/{source_id}/crawl-config", token, json={"enabled": True} | body)


def _audit(api: ApiHelper, source_id: str) -> list[tuple[str, Any, Any]]:
    async def rows(session: Any) -> list[Any]:
        result = await session.execute(
            text(
                "SELECT action, old_values, new_values FROM knowledge_audit_logs "
                "WHERE entity_id = :id ORDER BY created_at, id"
            ),
            {"id": source_id},
        )
        return [tuple(r) for r in result.all()]

    return api.run(rows)


@pytest.fixture
def ready(api: ApiHelper) -> dict[str, Any]:
    """An active website source with an enabled crawl configuration."""
    admin = _token(api, "admin")
    owner = _token(api, "owner")
    source_id = _website(api, admin)
    assert _config(api, admin, source_id).status_code == 200
    _set_status(api, owner, source_id, "approved", "active")
    return {"admin": admin, "owner": owner, "source_id": source_id}


# --- RBAC -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["member", "coach"])
def test_members_and_coaches_are_refused_everywhere(api: ApiHelper, ready: dict[str, Any], role: str) -> None:
    token = _token(api, role)
    source_id = ready["source_id"]
    job_id = api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", ready["admin"], json={}).json()["id"]
    calls = [
        ("GET", f"{SOURCES}/{source_id}/crawl-config", None),
        ("PUT", f"{SOURCES}/{source_id}/crawl-config", {"enabled": True}),
        ("POST", f"{SOURCES}/{source_id}/crawl-jobs", {}),
        ("GET", f"{SOURCES}/{source_id}/crawl-jobs", None),
        ("GET", f"{SOURCES}/{source_id}/crawl-pages", None),
        ("GET", f"{JOBS}/{job_id}", None),
        ("GET", f"{JOBS}/{job_id}/events", None),
        ("POST", f"{JOBS}/{job_id}/start", None),
        ("POST", f"{JOBS}/{job_id}/cancel", None),
    ]
    for method, path, body in calls:
        response = (
            api.send(method, path, token, json=body) if body is not None else api.send(method, path, token)
        )
        assert response.status_code == 403, (method, path, response.text)
    assert api.get(f"{JOBS}/{job_id}", ready["admin"]).json()["status"] == "pending"  # nothing changed


def test_unauthenticated_requests_are_refused(api: ApiHelper, ready: dict[str, Any]) -> None:
    assert api.client.get(f"{SOURCES}/{ready['source_id']}/crawl-config").status_code == 401
    assert api.client.post(f"{SOURCES}/{ready['source_id']}/crawl-jobs", json={}).status_code == 401


def test_admin_cannot_approve_or_activate_via_crawl_endpoints(api: ApiHelper) -> None:
    admin = _token(api, "admin")
    source_id = _website(api, admin)
    assert _config(api, admin, source_id).json()["source_status"] == "pending_review"
    response = api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", admin, json={"start": True})
    assert response.status_code == 409
    etag = api.get(f"{SOURCES}/{source_id}", admin).headers["ETag"]
    status = api.client.post(
        f"{SOURCES}/{source_id}/status",
        json={"status": "approved"},
        headers={"Authorization": f"Bearer {admin}", "If-Match": etag},
    )
    assert status.status_code == 403  # approval stays with knowledge.approve


# --- Configuration -------------------------------------------------------------------------------------


def test_config_defaults_and_etag(api: ApiHelper) -> None:
    admin = _token(api, "admin")
    source_id = _website(api, admin)
    response = api.send("PUT", f"{SOURCES}/{source_id}/crawl-config", admin, json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is False and body["allowed_domains"] == ["example.com"]
    assert (body["max_depth"], body["max_pages"], body["requests_per_second"]) == (3, 500, 1.0)
    assert body["robots_policy"] == "respect" and body["sitemap_discovery"] is True
    got = api.get(f"{SOURCES}/{source_id}/crawl-config", admin)
    assert got.headers["ETag"] == response.headers["ETag"]
    stale = api.client.put(
        f"{SOURCES}/{source_id}/crawl-config",
        json={"enabled": True},
        headers={"Authorization": f"Bearer {admin}", "If-Match": '"stale"'},
    )
    assert stale.status_code == 412


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"allowed_domains": ["evil.com"]}, "allowed_domains"),
        ({"allowed_domains": ["example.com", "https://evil.com/"]}, "allowed_domains"),
        ({"allowed_domains": ["*.example.com"]}, "allowed_domains"),
        ({"allowed_domains": ["127.0.0.1"]}, "allowed_domains"),
        ({"allowed_domains": ["localhost"]}, "allowed_domains"),
        ({"allowed_subdomains": ["evil-example.com"]}, "allowed_subdomains"),
        ({"allowed_subdomains": ["example.com.attacker.com"]}, "allowed_subdomains"),
        ({"allowed_subdomains": ["example.com"]}, "allowed_subdomains"),
        ({"include_patterns": ["/blog/*"]}, "include_patterns"),  # would exclude the seed URL
        ({"exclude_patterns": ["/*"]}, "include_patterns"),
    ],
)
def test_config_scope_validation(api: ApiHelper, body: dict[str, Any], field: str) -> None:
    admin = _token(api, "admin")
    source_id = _website(api, admin)
    response = _config(api, admin, source_id, **body)
    assert response.status_code == 422, response.text
    assert field in response.text


@pytest.mark.parametrize(
    "body",
    [
        {"max_depth": 11},
        {"max_depth": -1},
        {"max_pages": 0},
        {"max_pages": 10_001},
        {"requests_per_second": 10},
        {"requests_per_second": 0},
        {"concurrency": 5},
        {"connect_timeout_seconds": 0.1},
        {"read_timeout_seconds": 600},
        {"max_response_bytes": 100 * 1024 * 1024},
        {"robots_policy": "ignore"},
        {"user_agent": "Bad\nAgent"},
        {"include_patterns": ["no-leading-slash"]},
        {"allowed_domains": [f"d{i}.example.com" for i in range(21)]},
        {"status": "active"},  # unknown field
    ],
)
def test_config_bounds(api: ApiHelper, body: dict[str, Any]) -> None:
    admin = _token(api, "admin")
    source_id = _website(api, admin)
    assert _config(api, admin, source_id, **body).status_code == 422


def test_subdomains_need_explicit_listing(api: ApiHelper) -> None:
    admin = _token(api, "admin")
    source_id = _website(api, admin, url="https://www.example.com/")
    assert _config(api, admin, source_id, allowed_domains=["example.com"]).status_code == 422
    ok = _config(
        api, admin, source_id, allowed_domains=["example.com"], allowed_subdomains=["WWW.Example.com"]
    )
    assert ok.status_code == 200 and ok.json()["allowed_subdomains"] == ["www.example.com"]


def test_config_only_for_website_sources_and_not_archived(api: ApiHelper) -> None:
    admin = _token(api, "admin")
    owner = _token(api, "owner")
    document_source = _website(api, admin, url=None, source_type="document", ingestion_method="manual_upload")
    assert _config(api, admin, document_source).status_code == 409
    archived = _website(api, admin, url="https://example.org/")
    _set_status(api, owner, archived, "archived")
    assert _config(api, admin, archived).status_code == 409


def test_scope_change_on_active_source_requires_new_review(api: ApiHelper, ready: dict[str, Any]) -> None:
    admin, source_id = ready["admin"], ready["source_id"]
    # Operational change: no review reset.
    response = _config(api, admin, source_id, requests_per_second=0.5)
    assert response.status_code == 200 and response.json()["source_status"] == "active"
    # Scope change: back to pending_review, so it cannot be crawled until re-approved.
    response = _config(api, admin, source_id, requests_per_second=0.5, max_pages=900)
    assert response.json()["source_status"] == "pending_review"
    assert api.get(f"{SOURCES}/{source_id}", admin).json()["status"] == "pending_review"
    assert api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", admin, json={}).status_code == 409
    actions = [a for a, _, _ in _audit(api, source_id)]
    assert actions.count("crawl_config.updated") == 2 and "crawl_config.created" in actions
    last = [row for row in _audit(api, source_id) if row[0] == "crawl_config.updated"][-1]
    assert last[1]["source_status"] == "active" and last[2]["source_status"] == "pending_review"


def test_unchanged_config_writes_no_audit_row(api: ApiHelper, ready: dict[str, Any]) -> None:
    before = len(_audit(api, ready["source_id"]))
    assert _config(api, ready["admin"], ready["source_id"]).status_code == 200
    assert len(_audit(api, ready["source_id"])) == before


# --- Jobs ------------------------------------------------------------------------------------------------


def test_job_lifecycle_and_audit(api: ApiHelper, ready: dict[str, Any]) -> None:
    admin, source_id = ready["admin"], ready["source_id"]
    created = api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", admin, json={})
    assert created.status_code == 201, created.text
    job = created.json()
    assert job["status"] == "pending" and job["config_snapshot"]["seed_url"] == "https://example.com/"
    assert "worker_id" not in job and "lease_expires_at" not in job
    job_id = job["id"]
    assert api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", admin, json={}).status_code == 409
    for action, status in [
        ("start", "queued"),
        ("pause", "paused"),
        ("resume", "queued"),
        ("cancel", "cancelled"),
    ]:
        response = api.send("POST", f"{JOBS}/{job_id}/{action}", admin)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == status
    assert api.send("POST", f"{JOBS}/{job_id}/resume", admin).status_code == 409
    assert api.send("POST", f"{JOBS}/{job_id}/explode", admin).status_code == 422

    events = api.get(f"{JOBS}/{job_id}/events", admin).json()
    assert [e["to_status"] for e in events] == ["pending", "queued", "paused", "queued", "cancelled"]
    listing = api.get(f"{SOURCES}/{source_id}/crawl-jobs", admin).json()
    assert listing["total"] == 1 and listing["items"][0]["status"] == "cancelled"
    actions = [a for a, _, _ in _audit(api, source_id)]
    for action in [
        "crawl_job.created",
        "crawl_job.start",
        "crawl_job.pause",
        "crawl_job.resume",
        "crawl_job.cancel",
    ]:
        assert action in actions
    created_again = api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", admin, json={"start": True})
    assert created_again.status_code == 201 and created_again.json()["status"] == "queued"


def test_job_requires_enabled_config_and_active_source(api: ApiHelper, ready: dict[str, Any]) -> None:
    admin, owner, source_id = ready["admin"], ready["owner"], ready["source_id"]
    _config(api, admin, source_id, enabled=False)
    assert api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", admin, json={}).status_code == 409
    _config(api, admin, source_id, enabled=True)
    job_id = api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", admin, json={}).json()["id"]
    _set_status(api, owner, source_id, "paused")
    assert api.send("POST", f"{JOBS}/{job_id}/start", admin).status_code == 409  # source no longer active
    _set_status(api, owner, source_id, "archived")
    assert api.send("POST", f"{JOBS}/{job_id}/start", admin).status_code == 409
    assert api.send("POST", f"{JOBS}/{job_id}/cancel", admin).status_code == 200  # cleanup always allowed


def test_source_without_web_crawl_method_cannot_be_crawled(api: ApiHelper) -> None:
    admin = _token(api, "admin")
    owner = _token(api, "owner")
    source_id = _website(api, admin, ingestion_method="reference_only")
    assert _config(api, admin, source_id).status_code == 200
    _set_status(api, owner, source_id, "approved", "active")
    assert api.send("POST", f"{SOURCES}/{source_id}/crawl-jobs", admin, json={}).status_code == 409


def test_pages_listing_and_unknown_ids(api: ApiHelper, ready: dict[str, Any]) -> None:
    admin, source_id = ready["admin"], ready["source_id"]
    listing = api.get(f"{SOURCES}/{source_id}/crawl-pages", admin)
    assert listing.status_code == 200 and listing.json()["total"] == 0
    assert api.get(f"{SOURCES}/{source_id}/crawl-pages?crawl_status=bogus", admin).status_code == 422
    assert api.get(f"{JOBS}/{uuid.uuid4()}", admin).status_code == 404
    assert api.get(f"{SOURCES}/{uuid.uuid4()}/crawl-config", admin).status_code == 404
    assert api.get(f"{SOURCES}/{source_id}/crawl-pages?page_size=101", admin).status_code == 422
