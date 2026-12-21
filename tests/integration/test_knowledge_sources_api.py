"""Stage 3.2 knowledge source registration API against the local PostgreSQL test database.

DNS is replaced by a fake resolver (``get_url_validator`` override), so no test touches the network.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.knowledge.models import KnowledgeDocument
from app.modules.knowledge.url_validation import UrlValidator, get_url_validator
from tests.helpers import ApiHelper

pytestmark = pytest.mark.postgres

BASE = "/api/v1/knowledge/sources"

DNS: dict[str, list[str]] = {
    "doctorsarahhensley.com": ["93.184.216.34"],
    "www.youtube.com": ["142.250.80.46"],
    "rebind.example.com": ["93.184.216.34"],
    "internal-alias.example.com": ["10.0.0.7"],
}


@pytest.fixture
def dns() -> Iterator[dict[str, list[str]]]:
    yield {host: list(addresses) for host, addresses in DNS.items()}


@pytest.fixture
def kapi(api: ApiHelper, dns: dict[str, list[str]]) -> Iterator[ApiHelper]:
    async def resolve(host: str, port: int) -> list[str]:
        if host not in dns:
            raise OSError("NXDOMAIN")
        return dns[host]

    api.app.dependency_overrides[get_url_validator] = lambda: UrlValidator(resolve)
    yield api
    api.app.dependency_overrides.pop(get_url_validator, None)


def _token(api: ApiHelper, role: str) -> str:
    email = f"{role}-{uuid.uuid4().hex[:6]}@example.com"
    api.create_user(email, roles=[role])
    return api.login_token(email)


def _source(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "Dr. Sarah Hensley website",
        "source_type": "website",
        "base_url": "https://doctorsarahhensley.com/",
        "trust_level": "official",
        "ingestion_method": "web_crawl",
        **overrides,
    }


def _register(api: ApiHelper, token: str, **overrides: Any) -> dict[str, Any]:
    response = api.send("POST", BASE, token, json=_source(**overrides))
    assert response.status_code == 201, response.text
    return response.json()


def _audit(api: ApiHelper, entity_id: str) -> list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]]:
    async def _rows(session: AsyncSession) -> list[Any]:
        rows = await session.execute(
            text(
                "SELECT action, old_values, new_values FROM knowledge_audit_logs "
                "WHERE entity_id = :id ORDER BY created_at, id"
            ),
            {"id": entity_id},
        )
        return [tuple(r) for r in rows.all()]

    return api.run(_rows)


def _error(response: Any) -> dict[str, Any]:
    return response.json()["error"]


def _etag(api: ApiHelper, token: str, sid: str) -> str:
    response = api.get(f"{BASE}/{sid}", token)
    assert response.status_code == 200, response.text
    return response.headers["ETag"]


def _status(
    api: ApiHelper, token: str, sid: str, target: str, *, etag: str | None = None, **extra: Any
) -> Any:
    """Status change as an approver does it: with the ETag of the version just reviewed."""
    return api.client.post(
        f"{BASE}/{sid}/status",
        json={"status": target, **extra},
        headers={"Authorization": f"Bearer {token}", "If-Match": etag or _etag(api, token, sid)},
    )


# --- Registration -------------------------------------------------------------------------------


def test_admin_registers_a_source_pending_review(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")

    response = kapi.send(
        "POST", BASE, token, json=_source(base_url="HTTPS://DoctorSarahHensley.com:443/?utm_source=x#top")
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "pending_review"
    assert body["base_url"] == "https://doctorsarahhensley.com/"
    assert body["slug"] == "dr-sarah-hensley-website"
    assert body["created_by_id"] and body["created_by_id"] == body["updated_by_id"]
    assert response.headers["Location"] == f"{BASE}/{body['id']}"
    assert response.headers["ETag"].startswith('"')
    assert [a for a, _, _ in _audit(kapi, body["id"])] == ["source.registered"]


def test_registration_ignores_requested_status_and_protected_fields(kapi: ApiHelper) -> None:
    token = _token(kapi, "owner")
    for field, value in [
        ("status", "active"),
        ("created_by_id", str(uuid.uuid4())),
        ("id", str(uuid.uuid4())),
        ("created_at", "2020-01-01T00:00:00Z"),
    ]:
        response = kapi.send("POST", BASE, token, json=_source(**{field: value}))
        assert response.status_code == 422, field
        assert _error(response)["code"] == "validation_error"
    assert kapi.scalar("SELECT count(*) FROM knowledge_sources") == 0


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"name": ""}, "name"),
        ({"name": "x" * 201}, "name"),
        ({"source_type": "ftp_server"}, "source_type"),
        ({"trust_level": "absolute"}, "trust_level"),
        ({"base_url": "not a url"}, "base_url"),
        ({"base_url": "ftp://doctorsarahhensley.com/"}, "base_url"),
        ({"base_url": None}, "base_url"),  # a website needs a URL
        ({"slug": "Not A Slug!"}, "slug"),
        ({"metadata": {"k": "x" * 9000}}, "metadata"),
    ],
)
def test_invalid_registration_payloads(kapi: ApiHelper, overrides: dict[str, Any], field: str) -> None:
    token = _token(kapi, "admin")

    response = kapi.send("POST", BASE, token, json=_source(**overrides))

    assert response.status_code == 422, response.text
    assert field in response.text
    assert "9000" not in response.text and "x" * 50 not in response.text  # input is not echoed


def test_manual_entry_needs_no_url(kapi: ApiHelper) -> None:
    body = _register(
        kapi,
        _token(kapi, "admin"),
        source_type="manual_entry",
        base_url=None,
        ingestion_method="manual_upload",
    )
    assert body["base_url"] is None


def test_duplicate_url_after_normalization_is_rejected(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    _register(kapi, token)

    response = kapi.send(
        "POST", BASE, token, json=_source(name="Copy", base_url="https://DOCTORSARAHHENSLEY.com:443#x")
    )

    assert response.status_code == 409
    assert _error(response)["code"] == "conflict"
    assert kapi.scalar("SELECT count(*) FROM knowledge_sources") == 1


def test_slugs_are_unique(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    first = _register(kapi, token, base_url=None, source_type="manual_entry")
    second = _register(kapi, token, base_url=None, source_type="manual_entry")
    assert (first["slug"], second["slug"]) == ("dr-sarah-hensley-website", "dr-sarah-hensley-website-2")

    taken = kapi.send(
        "POST", BASE, token, json=_source(slug=first["slug"], base_url="https://www.youtube.com/")
    )
    assert taken.status_code == 409


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://127.0.0.1:80/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[fd00::1]/",
        "http://[fe80::1]/",
        "http://metadata.internal/",
        "https://doctorsarahhensley.com:8443/",
        "https://admin:pw@doctorsarahhensley.com/",
    ],
)
def test_registration_rejects_internal_destinations(kapi: ApiHelper, url: str) -> None:
    response = kapi.send("POST", BASE, _token(kapi, "admin"), json=_source(base_url=url))

    assert response.status_code == 422, response.text
    assert _error(response)["details"][0]["field"] == "base_url"
    assert "pw" not in response.text


def test_canonical_and_owner_are_checked(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    show = _register(kapi, token, name="Podcast", source_type="podcast_show", base_url=None)

    unknown = kapi.send("POST", BASE, token, json=_source(canonical_source_id=str(uuid.uuid4())))
    assert unknown.status_code == 422
    bad_owner = kapi.send("POST", BASE, token, json=_source(owner_user_id=str(uuid.uuid4())))
    assert bad_owner.status_code == 422

    platform = _register(
        kapi,
        token,
        name="YouTube channel",
        source_type="video_platform",
        base_url="https://www.youtube.com/@Dr.SarahHensley",
        trust_level="distribution",
        ingestion_method="reference_only",
        canonical_source_id=show["id"],
    )
    assert platform["canonical_source_id"] == show["id"]
    chained = kapi.send(
        "POST",
        BASE,
        token,
        json=_source(base_url=None, source_type="manual_entry", canonical_source_id=platform["id"]),
    )
    assert chained.status_code == 422  # canonical chains are not allowed


# --- Authorization ------------------------------------------------------------------------------


def test_anonymous_requests_are_rejected(kapi: ApiHelper) -> None:
    some_id = uuid.uuid4()
    for method, path in [
        ("POST", BASE),
        ("GET", BASE),
        ("GET", f"{BASE}/{some_id}"),
        ("PATCH", f"{BASE}/{some_id}"),
        ("POST", f"{BASE}/{some_id}/status"),
        ("POST", f"{BASE}/{some_id}/validate"),
        ("GET", f"{BASE}/{some_id}/references"),
        ("POST", f"{BASE}/{some_id}/references"),
    ]:
        assert kapi.client.request(method, path, json={}).status_code == 401, (method, path)


@pytest.mark.parametrize("role", ["coach", "member"])
def test_roles_without_knowledge_manage_are_forbidden(kapi: ApiHelper, role: str) -> None:
    source = _register(kapi, _token(kapi, "admin"))
    token = _token(kapi, role)
    sid = source["id"]

    assert kapi.send("POST", BASE, token, json=_source(name="x", base_url=None)).status_code == 403
    assert kapi.get(BASE, token).status_code == 403
    assert kapi.get(f"{BASE}/{sid}", token).status_code == 403
    assert kapi.send("PATCH", f"{BASE}/{sid}", token, json={"name": "Hijacked"}).status_code == 403
    assert kapi.send("POST", f"{BASE}/{sid}/status", token, json={"status": "approved"}).status_code == 403
    assert kapi.send("POST", f"{BASE}/{sid}/validate", token).status_code == 403
    assert kapi.get(f"{BASE}/{sid}/references", token).status_code == 403
    assert kapi.scalar("SELECT name FROM knowledge_sources WHERE id = :id", id=sid) == source["name"]


def test_admin_cannot_approve_or_activate(kapi: ApiHelper) -> None:
    """knowledge.manage registers; only knowledge.approve (owner, super_admin) changes status."""
    token = _token(kapi, "admin")
    sid = _register(kapi, token)["id"]

    for target in ["approved", "active"]:
        response = kapi.send("POST", f"{BASE}/{sid}/status", token, json={"status": target})
        assert response.status_code == 403
    assert kapi.scalar("SELECT status FROM knowledge_sources WHERE id = :id", id=sid) == "pending_review"


def test_permission_removed_from_role_takes_effect_immediately(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    assert kapi.get(BASE, token).status_code == 200
    kapi.scalar(
        "DELETE FROM role_permissions WHERE role_id = (SELECT id FROM roles WHERE name = 'admin') "
        "AND permission_id = (SELECT id FROM permissions WHERE code = 'knowledge.manage') RETURNING 1"
    )
    assert kapi.get(BASE, token).status_code == 403


# --- Read ---------------------------------------------------------------------------------------


def test_get_source_and_errors(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    created = _register(kapi, token, metadata={"note": "official site"})

    response = kapi.get(f"{BASE}/{created['id']}", token)
    assert response.status_code == 200
    assert response.json() == created
    assert response.headers["ETag"]

    missing = kapi.get(f"{BASE}/{uuid.uuid4()}", token)
    assert missing.status_code == 404 and _error(missing)["code"] == "not_found"
    assert kapi.get(f"{BASE}/not-a-uuid", token).status_code == 422


def test_list_pagination_filters_search_and_sorting(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    names = ["Alpha 100%", "Beta_show", "Gamma"]
    for name in names:
        _register(
            kapi,
            token,
            name=name,
            base_url=None,
            source_type="manual_entry",
            ingestion_method="manual_upload",
        )
    _register(kapi, token, name="Delta site", sensitivity_level="public", trust_level="third_party")

    page = kapi.get(BASE, token, params={"page_size": 2, "sort": "name", "order": "asc"}).json()
    assert page["total"] == 4 and page["page"] == 1 and page["page_size"] == 2
    assert [s["name"] for s in page["items"]] == ["Alpha 100%", "Beta_show"]
    page2 = kapi.get(BASE, token, params={"page_size": 2, "page": 2, "sort": "name", "order": "asc"}).json()
    assert [s["name"] for s in page2["items"]] == ["Delta site", "Gamma"]
    beyond = kapi.get(BASE, token, params={"page": 50}).json()
    assert beyond["items"] == [] and beyond["total"] == 4

    def names_for(**params: Any) -> list[str]:
        return sorted(s["name"] for s in kapi.get(BASE, token, params=params).json()["items"])

    assert names_for(search="100%") == ["Alpha 100%"]  # % is literal, not a wildcard
    assert names_for(search="a_") == ["Beta_show"]  # _ is literal (as a wildcard it matches all)
    assert names_for(search="beta") == ["Beta_show"]
    assert names_for(source_type="website") == ["Delta site"]
    assert names_for(sensitivity_level="public") == ["Delta site"]
    assert names_for(trust_level="third_party") == ["Delta site"]
    assert len(names_for(status="pending_review")) == 4
    assert names_for(status="active") == []

    summary = page["items"][0]
    assert "metadata" not in summary and "created_by_id" not in summary  # list stays lean


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page": 10_001},
        {"page_size": 0},
        {"page_size": 101},
        {"sort": "password"},
        {"order": "sideways"},
        {"status": "deleted"},
        {"source_type": "x"},
        {"search": ""},
        {"search": "x" * 101},
    ],
)
def test_list_rejects_invalid_parameters(kapi: ApiHelper, params: dict[str, Any]) -> None:
    assert kapi.get(BASE, _token(kapi, "admin"), params=params).status_code == 422


# --- Update -------------------------------------------------------------------------------------


def test_patch_updates_metadata_and_audits(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    created = _register(kapi, token)

    response = kapi.send(
        "PATCH",
        f"{BASE}/{created['id']}",
        token,
        json={"name": "Official website", "description": "Main site"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["name"], body["description"], body["slug"]) == (
        "Official website",
        "Main site",
        created["slug"],
    )
    assert body["updated_at"] > created["updated_at"]  # so the ETag changes too
    _, old, new = _audit(kapi, created["id"])[-1]
    assert old == {"name": created["name"], "description": ""}
    assert new == {"name": "Official website", "description": "Main site"}


def test_patch_without_changes_writes_no_audit_row(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    created = _register(kapi, token)

    response = kapi.send("PATCH", f"{BASE}/{created['id']}", token, json={"name": created["name"]})

    assert response.status_code == 200
    assert len(_audit(kapi, created["id"])) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "active"},
        {"status": "approved"},
        {"slug": "new-slug"},
        {"created_by_id": str(uuid.uuid4())},
        {"updated_by_id": str(uuid.uuid4())},
        {"id": str(uuid.uuid4())},
        {"created_at": "2020-01-01T00:00:00Z"},
        {"unknown": 1},
        {"name": None},
        {"trust_level": None},
    ],
)
def test_patch_rejects_protected_unknown_and_null_fields(kapi: ApiHelper, payload: dict[str, Any]) -> None:
    token = _token(kapi, "owner")
    created = _register(kapi, token)

    response = kapi.send("PATCH", f"{BASE}/{created['id']}", token, json=payload)

    assert response.status_code == 422, response.text
    row = kapi.get(f"{BASE}/{created['id']}", token).json()
    assert row == created


def test_patch_url_is_normalized_checked_and_deduplicated(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    first = _register(kapi, token)
    second = _register(kapi, token, name="YouTube", base_url="https://www.youtube.com/@Dr.SarahHensley")

    dup = kapi.send(
        "PATCH", f"{BASE}/{second['id']}", token, json={"base_url": "HTTPS://doctorsarahhensley.com"}
    )
    assert dup.status_code == 409
    internal = kapi.send("PATCH", f"{BASE}/{second['id']}", token, json={"base_url": "http://127.0.0.1/"})
    assert internal.status_code == 422
    removed = kapi.send("PATCH", f"{BASE}/{first['id']}", token, json={"base_url": None})
    assert removed.status_code == 422  # a website keeps a URL
    ok = kapi.send(
        "PATCH",
        f"{BASE}/{second['id']}",
        token,
        json={"base_url": "https://www.youtube.com/@Dr.SarahHensley/?utm_x=1"},
    )
    assert ok.status_code == 200 and ok.json()["base_url"] == "https://www.youtube.com/@Dr.SarahHensley/"


def test_patch_with_stale_etag_is_rejected(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    created = kapi.send("POST", BASE, token, json=_source())
    etag = created.headers["ETag"]
    sid = created.json()["id"]

    first = kapi.client.patch(
        f"{BASE}/{sid}", json={"name": "One"}, headers={"Authorization": f"Bearer {token}", "If-Match": etag}
    )
    assert first.status_code == 200, first.text  # matching ETag
    stale = kapi.client.patch(
        f"{BASE}/{sid}", json={"name": "Two"}, headers={"Authorization": f"Bearer {token}", "If-Match": etag}
    )
    assert stale.status_code == 412 and _error(stale)["code"] == "precondition_failed"
    fresh = kapi.client.patch(
        f"{BASE}/{sid}",
        json={"name": "Two"},
        headers={"Authorization": f"Bearer {token}", "If-Match": first.headers["ETag"]},
    )
    assert fresh.status_code == 200


def test_editing_review_fields_of_an_approved_source_resets_review(kapi: ApiHelper) -> None:
    """No approval bypass: an admin cannot swap the URL of an approved/active source unreviewed."""
    owner = _token(kapi, "owner")
    admin = _token(kapi, "admin")
    sid = _register(kapi, admin)["id"]
    for target in ["approved", "active"]:
        assert _status(kapi, owner, sid, target).status_code == 200

    harmless = kapi.send("PATCH", f"{BASE}/{sid}", admin, json={"description": "Updated"})
    assert harmless.json()["status"] == "active"

    swapped = kapi.send("PATCH", f"{BASE}/{sid}", admin, json={"base_url": "https://www.youtube.com/"})
    assert swapped.status_code == 200
    assert swapped.json()["status"] == "pending_review"
    _, old, new = _audit(kapi, sid)[-1]
    assert old["status"] == "active" and new["status"] == "pending_review"

    for field, value in [("trust_level", "third_party"), ("sensitivity_level", "public")]:
        assert _status(kapi, owner, sid, "approved").status_code == 200
        response = kapi.send("PATCH", f"{BASE}/{sid}", admin, json={field: value})
        assert response.json()["status"] == "pending_review", field


def test_archived_sources_cannot_be_edited(kapi: ApiHelper) -> None:
    owner = _token(kapi, "owner")
    sid = _register(kapi, owner)["id"]
    assert _status(kapi, owner, sid, "archived").status_code == 200

    assert kapi.send("PATCH", f"{BASE}/{sid}", owner, json={"name": "Revived"}).status_code == 409
    revive = _status(kapi, owner, sid, "pending_review")
    assert revive.status_code == 409


def test_patch_missing_source_and_invalid_uuid(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    assert kapi.send("PATCH", f"{BASE}/{uuid.uuid4()}", token, json={"name": "x"}).status_code == 404
    assert kapi.send("PATCH", f"{BASE}/123", token, json={"name": "x"}).status_code == 422


# --- Lifecycle ----------------------------------------------------------------------------------


def test_owner_walks_the_lifecycle(kapi: ApiHelper) -> None:
    owner = _token(kapi, "owner")
    sid = _register(kapi, _token(kapi, "admin"))["id"]

    def move(target: str, **extra: Any) -> Any:
        return _status(kapi, owner, sid, target, **extra)

    assert move("active").status_code == 409  # cannot skip approval
    assert move("rejected").status_code == 422  # a reason is required
    assert move("rejected", reason="Not ours").status_code == 200
    assert move("approved").status_code == 409
    assert move("pending_review").status_code == 200
    for target in ["approved", "active", "paused", "active", "archived"]:
        response = move(target)
        assert response.status_code == 200, (target, response.text)
        assert response.json()["status"] == target
    assert move("active").status_code == 409

    actions = [a for a, _, _ in _audit(kapi, sid)]
    assert actions.count("source.status_changed") == 7
    assert move("bogus").status_code == 422


# --- URL validation endpoint --------------------------------------------------------------------


def test_validate_reports_structured_results_without_fetching(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    sid = _register(kapi, token)["id"]

    response = kapi.send("POST", f"{BASE}/{sid}/validate", token)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["valid"] is True and body["fetch_performed"] is False
    assert body["normalized_url"] == "https://doctorsarahhensley.com/"
    assert [c["check"] for c in body["checks"]] == ["structure", "dns"]
    assert all(c["passed"] for c in body["checks"])
    assert body["resolved_addresses"] == ["93.184.216.34"]
    assert _audit(kapi, sid)[-1][0] == "source.url_validated"
    assert kapi.scalar("SELECT status FROM knowledge_sources WHERE id = :id", id=sid) == "pending_review"


def test_validate_detects_dns_rebinding(kapi: ApiHelper, dns: dict[str, list[str]]) -> None:
    token = _token(kapi, "admin")
    sid = _register(kapi, token, base_url="https://rebind.example.com/")["id"]
    assert kapi.send("POST", f"{BASE}/{sid}/validate", token).json()["valid"] is True

    dns["rebind.example.com"] = ["127.0.0.1"]
    body = kapi.send("POST", f"{BASE}/{sid}/validate", token).json()
    assert body["valid"] is False
    assert body["checks"][-1] == {"check": "dns", "passed": False, "message": body["checks"][-1]["message"]}
    assert "127.0.0.1" not in str(body["resolved_addresses"])
    _, _, new = _audit(kapi, sid)[-1]
    assert new == {"valid": False, "failed_checks": ["dns"]}


def test_validate_rejects_names_resolving_internally(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    sid = _register(kapi, token, base_url="https://internal-alias.example.com/")["id"]
    assert kapi.send("POST", f"{BASE}/{sid}/validate", token).json()["valid"] is False


def test_validate_source_without_url_and_missing_source(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    sid = _register(kapi, token, source_type="manual_entry", base_url=None)["id"]

    body = kapi.send("POST", f"{BASE}/{sid}/validate", token).json()
    assert body["valid"] is False and body["checks"][0]["check"] == "presence"
    assert kapi.send("POST", f"{BASE}/{uuid.uuid4()}/validate", token).status_code == 404


# --- References ---------------------------------------------------------------------------------


def _add_document(api: ApiHelper, source_id: str) -> str:
    async def _create(session: AsyncSession) -> str:
        document = KnowledgeDocument(
            source_id=uuid.UUID(source_id),
            title="Episode 1",
            document_type="article",
            sensitivity_level="public",
        )
        session.add(document)
        await session.commit()
        return str(document.id)

    return api.run(_create)


def test_references_are_normalized_deduplicated_and_canonical(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    show = _register(kapi, token, name="Podcast", source_type="podcast_show", base_url=None)
    youtube = _register(
        kapi,
        token,
        name="YouTube",
        source_type="video_platform",
        base_url="https://www.youtube.com/@Dr.SarahHensley",
        canonical_source_id=show["id"],
    )
    other = _register(kapi, token, name="Other", source_type="manual_entry", base_url=None)
    episode = _add_document(kapi, show["id"])
    stranger = _add_document(kapi, other["id"])
    refs = f"{BASE}/{youtube['id']}/references"

    def ref(**overrides: Any) -> dict[str, Any]:
        return {
            "reference_url": "https://www.youtube.com/watch?v=abc123&utm_source=share",
            "platform": "youtube",
            "reference_type": "episode",
            "external_id": "abc123",
            "document_id": episode,
            "is_canonical": True,
            **overrides,
        }

    created = kapi.send("POST", refs, token, json=ref())
    assert created.status_code == 201, created.text
    assert created.json()["reference_url"] == "https://www.youtube.com/watch?v=abc123"
    assert created.json()["verification_status"] == "unverified"

    same_url = kapi.send(
        "POST", refs, token, json=ref(reference_url="HTTPS://www.youtube.com/watch?v=abc123#t=5")
    )
    assert same_url.status_code == 409
    same_id = kapi.send(
        "POST", refs, token, json=ref(reference_url="https://www.youtube.com/watch?v=x", is_canonical=False)
    )
    assert same_id.status_code == 409
    second_canonical = kapi.send(
        "POST", refs, token, json=ref(reference_url="https://www.youtube.com/watch?v=y", external_id="y")
    )
    assert second_canonical.status_code == 409  # one canonical reference per document
    unrelated = kapi.send(
        "POST",
        refs,
        token,
        json=ref(
            reference_url="https://www.youtube.com/watch?v=z",
            external_id="z",
            document_id=stranger,
            is_canonical=False,
        ),
    )
    assert unrelated.status_code == 422
    canonical_without_doc = kapi.send(
        "POST",
        refs,
        token,
        json=ref(reference_url="https://www.youtube.com/c", external_id=None, document_id=None),
    )
    assert canonical_without_doc.status_code == 422
    internal = kapi.send("POST", refs, token, json=ref(reference_url="http://10.0.0.1/", external_id=None))
    assert internal.status_code == 422

    channel = kapi.send(
        "POST",
        refs,
        token,
        json=ref(
            reference_url="https://www.youtube.com/@Dr.SarahHensley",
            reference_type="channel",
            external_id=None,
            document_id=None,
            is_canonical=False,
        ),
    )
    assert channel.status_code == 201

    listing = kapi.get(refs, token).json()
    assert listing["total"] == 2
    assert kapi.scalar("SELECT count(*) FROM knowledge_documents") == 2  # no episode was duplicated
    assert kapi.scalar("SELECT count(*) FROM knowledge_audit_logs WHERE action = 'reference.registered'") == 2


def test_references_on_missing_or_archived_sources(kapi: ApiHelper) -> None:
    owner = _token(kapi, "owner")
    sid = _register(kapi, owner)["id"]
    payload = {
        "reference_url": "https://doctorsarahhensley.com/about",
        "platform": "website",
        "reference_type": "page",
    }

    assert kapi.send("POST", f"{BASE}/{uuid.uuid4()}/references", owner, json=payload).status_code == 404
    assert kapi.get(f"{BASE}/{uuid.uuid4()}/references", owner).status_code == 404
    assert _status(kapi, owner, sid, "archived").status_code == 200
    assert kapi.send("POST", f"{BASE}/{sid}/references", owner, json=payload).status_code == 409
    assert (
        kapi.send(
            "POST", f"{BASE}/{sid}/references", owner, json={**payload, "verification_status": "verified"}
        ).status_code
        == 422
    )


# --- Fix 1: status changes require If-Match ---------------------------------------------------


def _post_status(api: ApiHelper, token: str, sid: str, body: dict[str, Any], **headers: str) -> Any:
    return api.client.post(
        f"{BASE}/{sid}/status", json=body, headers={"Authorization": f"Bearer {token}", **headers}
    )


@pytest.mark.parametrize("header", [None, "", "*", "  *  "])
def test_status_change_without_a_specific_etag_is_428(kapi: ApiHelper, header: str | None) -> None:
    owner = _token(kapi, "owner")
    sid = _register(kapi, owner)["id"]
    headers = {} if header is None else {"If-Match": header}

    response = _post_status(kapi, owner, sid, {"status": "approved"}, **headers)

    assert response.status_code == 428
    assert _error(response)["code"] == "precondition_required"
    assert kapi.scalar("SELECT status FROM knowledge_sources WHERE id = :id", id=sid) == "pending_review"
    assert [a for a, _, _ in _audit(kapi, sid)] == ["source.registered"]


def test_status_change_with_matching_etag_succeeds_and_returns_new_etag(kapi: ApiHelper) -> None:
    owner = _token(kapi, "owner")
    sid = _register(kapi, owner)["id"]
    etag = _etag(kapi, owner, sid)

    response = _post_status(
        kapi, owner, sid, {"status": "approved", "reason": "Checked"}, **{"If-Match": etag}
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"
    assert response.headers["ETag"] != etag
    # The returned ETag is the one the next decision must use.
    activate = _post_status(kapi, owner, sid, {"status": "active"}, **{"If-Match": response.headers["ETag"]})
    assert activate.status_code == 200


def test_status_change_with_stale_etag_is_412(kapi: ApiHelper) -> None:
    owner = _token(kapi, "owner")
    sid = _register(kapi, owner)["id"]
    stale = _etag(kapi, owner, sid)
    assert _status(kapi, owner, sid, "approved").status_code == 200  # someone else decided first

    response = _post_status(kapi, owner, sid, {"status": "archived"}, **{"If-Match": stale})

    assert response.status_code == 412 and _error(response)["code"] == "precondition_failed"
    assert kapi.scalar("SELECT status FROM knowledge_sources WHERE id = :id", id=sid) == "approved"


def test_approval_cannot_apply_to_a_version_edited_after_review(kapi: ApiHelper) -> None:
    """The owner reviews v1; an admin then swaps the URL; the owner's approval must not land on v2."""
    owner = _token(kapi, "owner")
    admin = _token(kapi, "admin")
    sid = _register(kapi, admin)["id"]
    reviewed = _etag(kapi, owner, sid)

    edited = kapi.send("PATCH", f"{BASE}/{sid}", admin, json={"base_url": "https://www.youtube.com/"})
    assert edited.status_code == 200 and edited.json()["status"] == "pending_review"

    approve = _post_status(kapi, owner, sid, {"status": "approved"}, **{"If-Match": reviewed})
    assert approve.status_code == 412
    assert kapi.scalar("SELECT status FROM knowledge_sources WHERE id = :id", id=sid) == "pending_review"
    assert "source.status_changed" not in [a for a, _, _ in _audit(kapi, sid)]


def test_weak_and_listed_etags_are_compared_correctly(kapi: ApiHelper) -> None:
    owner = _token(kapi, "owner")
    sid = _register(kapi, owner)["id"]
    etag = _etag(kapi, owner, sid)

    listed = _post_status(kapi, owner, sid, {"status": "approved"}, **{"If-Match": f'"other", W/{etag}'})
    assert listed.status_code == 200


def test_precondition_checks_do_not_leak_existence_or_bypass_rbac(kapi: ApiHelper) -> None:
    owner = _token(kapi, "owner")
    admin = _token(kapi, "admin")
    sid = _register(kapi, owner)["id"]
    etag = _etag(kapi, owner, sid)

    assert _post_status(kapi, admin, sid, {"status": "approved"}, **{"If-Match": etag}).status_code == 403
    assert _post_status(kapi, owner, str(uuid.uuid4()), {"status": "approved"}).status_code == 404
    assert (
        _post_status(kapi, owner, sid, {"status": "approved"}, **{"If-Match": "x" * 201}).status_code == 422
    )


# --- Fix 3: reason length ------------------------------------------------------------------------


def test_reason_of_500_characters_is_stored_whole_and_501_is_rejected(kapi: ApiHelper) -> None:
    owner = _token(kapi, "owner")
    sid = _register(kapi, owner)["id"]

    too_long = _status(kapi, owner, sid, "rejected", reason="r" * 501)
    assert too_long.status_code == 422
    assert "r" * 50 not in too_long.text

    ok = _status(kapi, owner, sid, "rejected", reason="r" * 500)
    assert ok.status_code == 200, ok.text
    _, _, new = _audit(kapi, sid)[-1]
    assert new["reason"] == "r" * 500  # not truncated by audit redaction


# --- Fix 2: secret-style query parameters ----------------------------------------------------------

SECRET_URLS = [
    "https://feeds.example.com/private.xml?token=SECRETVALUE123",
    "https://feeds.example.com/private.xml?country=us&Access_Token=SECRETVALUE123",
    "https://feeds.example.com/private.xml?%61pi%5Fkey=SECRETVALUE123",
    "https://bucket.s3.amazonaws.com/o.mp3?X-Amz-Credential=AKIA&X-Amz-Signature=SECRETVALUE123",
    "https://feeds.example.com/f?a=1;sig=SECRETVALUE123",
]


def _no_secret_anywhere(api: ApiHelper) -> None:
    for table, column in [
        ("knowledge_sources", "base_url"),
        ("knowledge_source_references", "reference_url"),
    ]:
        assert api.scalar(f"SELECT count(*) FROM {table} WHERE {column} LIKE '%SECRETVALUE%'") == 0
    assert (
        api.scalar("SELECT count(*) FROM knowledge_audit_logs WHERE new_values::text LIKE '%SECRETVALUE%'")
        == 0
    )
    assert (
        api.scalar("SELECT count(*) FROM knowledge_audit_logs WHERE old_values::text LIKE '%SECRETVALUE%'")
        == 0
    )


@pytest.mark.parametrize("url", SECRET_URLS)
def test_registration_rejects_secret_query_parameters(kapi: ApiHelper, url: str) -> None:
    response = kapi.send(
        "POST", BASE, _token(kapi, "admin"), json=_source(base_url=url, source_type="podcast_platform")
    )

    assert response.status_code == 422, response.text
    error = _error(response)
    assert error["details"][0]["field"] == "base_url"
    assert "SECRETVALUE" not in response.text and "AKIA" not in response.text
    assert kapi.scalar("SELECT count(*) FROM knowledge_sources") == 0
    _no_secret_anywhere(kapi)


def test_patch_rejects_secret_query_parameters(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    created = _register(kapi, token)

    for url in SECRET_URLS:
        response = kapi.send("PATCH", f"{BASE}/{created['id']}", token, json={"base_url": url})
        assert response.status_code == 422, url
        assert "SECRETVALUE" not in response.text
    assert kapi.get(f"{BASE}/{created['id']}", token).json() == created
    assert [a for a, _, _ in _audit(kapi, created["id"])] == ["source.registered"]
    _no_secret_anywhere(kapi)


def test_references_reject_secret_query_parameters(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    sid = _register(kapi, token)["id"]

    for url in SECRET_URLS:
        response = kapi.send(
            "POST",
            f"{BASE}/{sid}/references",
            token,
            json={"reference_url": url, "platform": "other", "reference_type": "episode"},
        )
        assert response.status_code == 422, url
        assert _error(response)["details"][0]["field"] == "reference_url"
        assert "SECRETVALUE" not in response.text
    assert kapi.scalar("SELECT count(*) FROM knowledge_source_references") == 0
    _no_secret_anywhere(kapi)


def test_ordinary_query_parameters_are_still_accepted(kapi: ApiHelper) -> None:
    token = _token(kapi, "admin")
    body = _register(
        kapi,
        token,
        base_url="https://doctorsarahhensley.com/podcast?country=us&page=2&pageToken=abc&author=sarah",
    )
    assert (
        body["base_url"]
        == "https://doctorsarahhensley.com/podcast?author=sarah&country=us&page=2&pageToken=abc"
    )


def test_concurrent_decisions_with_the_same_etag_apply_exactly_once(kapi: ApiHelper) -> None:
    """Row lock + ETag check + write in one transaction: two approvers racing on the same
    reviewed version cannot both succeed; the loser gets 412 and nothing is overwritten."""
    import asyncio
    from datetime import UTC, datetime

    from app.modules.authentication.principal import AuthenticatedUser
    from app.modules.knowledge import sources as service
    from app.modules.knowledge.schemas import SourceStatusChange

    owner_email = f"owner-{uuid.uuid4().hex[:6]}@example.com"
    owner = kapi.create_user(owner_email, roles=["owner"])
    token = kapi.login_token(owner_email)
    sid = _register(kapi, token)["id"]
    etag = _etag(kapi, token, sid)
    actor = AuthenticatedUser(
        id=owner.id,
        email=owner_email,
        first_name="Test",
        last_name="User",
        is_verified=True,
        last_login_at=datetime.now(UTC),
        roles=frozenset({"owner"}),
        permissions=frozenset({"knowledge.manage", "knowledge.approve"}),
        session_id=uuid.uuid4(),
    )

    async def race(_: AsyncSession) -> list[Any]:
        factory = kapi.app.state.database.session_factory

        async def decide(change: SourceStatusChange) -> Any:
            async with factory() as session:
                source = await service.change_source_status(
                    session, actor, uuid.UUID(sid), change, if_match=etag
                )
                return source.status

        return await asyncio.gather(
            decide(SourceStatusChange(status="approved")),
            decide(SourceStatusChange(status="rejected", reason="Duplicate")),
            return_exceptions=True,
        )

    outcomes = kapi.run(race)

    winners = [o for o in outcomes if isinstance(o, str)]
    losers = [o for o in outcomes if isinstance(o, service.PreconditionFailedError)]
    assert len(winners) == 1 and len(losers) == 1, outcomes
    assert kapi.scalar("SELECT status FROM knowledge_sources WHERE id = :id", id=sid) == winners[0]
    assert [a for a, _, _ in _audit(kapi, sid)].count("source.status_changed") == 1
