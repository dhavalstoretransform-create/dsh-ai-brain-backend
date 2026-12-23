"""Stage 3.3 knowledge documents, uploads, versions and review against the local test database.

Files go to a per-test temporary storage root; nothing touches Neon or a real object store.
"""

import hashlib
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.modules.knowledge.uploads import upload_temp_dir
from tests import kms_files
from tests.helpers import ApiHelper

pytestmark = pytest.mark.postgres

DOCS = "/api/v1/knowledge/documents"
SOURCES = "/api/v1/knowledge/sources"
MAX_BYTES = 64 * 1024


@pytest.fixture
def storage_root(tmp_path: Path) -> Path:
    return tmp_path / "storage"


@pytest.fixture
def dapi(make_api: Callable[..., ApiHelper], storage_root: Path) -> ApiHelper:
    return make_api(STORAGE_LOCAL_ROOT=str(storage_root), UPLOAD_MAX_BYTES=MAX_BYTES)


def _token(api: ApiHelper, role: str) -> str:
    email = f"{role}-{uuid.uuid4().hex[:6]}@example.com"
    api.create_user(email, roles=[role])
    return api.login_token(email)


def _source(api: ApiHelper, token: str, **overrides: Any) -> str:
    body = {
        "name": f"Source {uuid.uuid4().hex[:6]}",
        "source_type": "document",
        "trust_level": "official",
        "ingestion_method": "manual_upload",
        **overrides,
    }
    response = api.send("POST", SOURCES, token, json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _document(api: ApiHelper, token: str, source_id: str, **overrides: Any) -> dict[str, Any]:
    response = api.send(
        "POST",
        DOCS,
        token,
        json={"source_id": source_id, "title": "Owner FAQ", "document_type": "guide", **overrides},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _upload(
    api: ApiHelper,
    token: str,
    document_id: str,
    data: bytes,
    filename: str | None = "faq.pdf",
    *,
    content_type: str = "application/octet-stream",
    params: dict[str, str] | None = None,
    **headers: str,
) -> Any:
    all_headers = {"Authorization": f"Bearer {token}", "Content-Type": content_type, **headers}
    if filename is not None:
        all_headers["X-Filename"] = filename
    return api.client.post(f"{DOCS}/{document_id}/upload", content=data, headers=all_headers, params=params)


def _audit(api: ApiHelper, entity_id: str) -> list[tuple[str, dict[str, Any] | None]]:
    from sqlalchemy import text

    async def _rows(session: Any) -> list[Any]:
        rows = await session.execute(
            text(
                "SELECT action, new_values FROM knowledge_audit_logs "
                "WHERE entity_id = :id ORDER BY created_at, id"
            ),
            {"id": entity_id},
        )
        return [tuple(r) for r in rows.all()]

    return api.run(_rows)


def _stored_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


def _temp_uploads() -> set[str]:
    return set(os.listdir(upload_temp_dir()))


@pytest.fixture
def setup(dapi: ApiHelper) -> dict[str, Any]:
    admin = _token(dapi, "admin")
    owner = _token(dapi, "owner")
    source_id = _source(dapi, admin)
    document = _document(dapi, admin, source_id)
    return {
        "admin": admin,
        "owner": owner,
        "source_id": source_id,
        "document": document,
        "doc_id": document["id"],
    }


# --- Registration -------------------------------------------------------------------------------


def test_register_document_starts_discovered(dapi: ApiHelper) -> None:
    admin = _token(dapi, "admin")
    source_id = _source(dapi, admin)

    response = dapi.send(
        "POST",
        DOCS,
        admin,
        json={
            "source_id": source_id,
            "title": "  Owner FAQ  ",
            "document_type": "guide",
            "external_id": "faq-2026",
            "canonical_url": "HTTPS://DoctorSarahHensley.com/faq?utm_source=x",
            "language": "en-US",
            "sensitivity_level": "confidential",
            "published_at": "2026-01-15T10:00:00Z",
            "metadata": {"pages": 12},
        },
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "discovered" and body["current_version_id"] is None
    assert body["title"] == "Owner FAQ" and body["canonical_url"] == "https://doctorsarahhensley.com/faq"
    assert body["created_by_id"] and body["created_by_id"] == body["updated_by_id"]
    assert response.headers["Location"] == f"{DOCS}/{body['id']}" and response.headers["ETag"]
    assert [a for a, _ in _audit(dapi, body["id"])] == ["document.registered"]


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"title": ""}, "title"),
        ({"title": "x" * 501}, "title"),
        ({"document_type": "spreadsheet"}, "document_type"),
        ({"language": "english"}, "language"),
        ({"language": "fr"}, "language"),  # English-only platform (Stage 3.8.2)
        ({"language": "ar"}, "language"),
        ({"language": "de-DE"}, "language"),
        ({"language": "en-"}, "language"),
        ({"language": "eng"}, "language"),
        ({"language": "en_US"}, "language"),
        ({"language": "en-Latn-US-x-abcd"}, "language"),  # 17 characters: wider than the column
        ({"published_at": "2026-01-15T10:00:00"}, "published_at"),  # naive datetime
        ({"status": "active"}, "status"),
        ({"current_version_id": str(uuid.uuid4())}, "current_version_id"),
        ({"created_by_id": str(uuid.uuid4())}, "created_by_id"),
        ({"canonical_url": "http://127.0.0.1/admin"}, "canonical_url"),
        ({"canonical_url": "https://example.com/f?token=SECRETVALUE"}, "canonical_url"),
        ({"metadata": {"k": "x" * 9000}}, "metadata"),
    ],
)
def test_invalid_registrations(
    setup: dict[str, Any], dapi: ApiHelper, overrides: dict[str, Any], field: str
) -> None:
    response = dapi.send(
        "POST",
        DOCS,
        setup["admin"],
        json={"source_id": setup["source_id"], "title": "T", "document_type": "guide", **overrides},
    )
    assert response.status_code == 422, response.text
    assert field in response.text and "SECRETVALUE" not in response.text


@pytest.mark.parametrize("language", ["en", "en-US", "en-GB", "en-us", "en-001", "en-Latn-US"])
def test_english_language_tags_are_accepted_as_sent(
    setup: dict[str, Any], dapi: ApiHelper, language: str
) -> None:
    body = {"source_id": setup["source_id"], "title": "T", "document_type": "guide", "language": language}
    created = dapi.send("POST", DOCS, setup["admin"], json=body)
    assert created.status_code == 201, created.text
    assert created.json()["language"] == language
    updated = dapi.send("PATCH", f"{DOCS}/{setup['doc_id']}", setup["admin"], json={"language": language})
    assert updated.status_code == 200, updated.text
    assert updated.json()["language"] == language


def test_source_must_exist_and_be_eligible(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin = setup["admin"]
    missing = dapi.send(
        "POST", DOCS, admin, json={"source_id": str(uuid.uuid4()), "title": "T", "document_type": "guide"}
    )
    assert missing.status_code == 422
    for status in ["rejected", "archived"]:
        source_id = _source(dapi, admin)
        dapi.scalar(
            "UPDATE knowledge_sources SET status = :s WHERE id = :id RETURNING 1", s=status, id=source_id
        )
        response = dapi.send(
            "POST", DOCS, admin, json={"source_id": source_id, "title": "T", "document_type": "guide"}
        )
        assert response.status_code == 409, status
    for status in ["approved", "active", "paused"]:
        source_id = _source(dapi, admin)
        dapi.scalar(
            "UPDATE knowledge_sources SET status = :s WHERE id = :id RETURNING 1", s=status, id=source_id
        )
        _document(dapi, admin, source_id)


def test_duplicates_are_refused(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, source_id = setup["admin"], setup["source_id"]
    _document(dapi, admin, source_id, external_id="s1e1", canonical_url="https://doctorsarahhensley.com/e1")

    same_url = dapi.send(
        "POST",
        DOCS,
        admin,
        json={
            "source_id": source_id,
            "title": "T",
            "document_type": "guide",
            "canonical_url": "https://DOCTORSARAHHENSLEY.com/e1#x",
        },
    )
    assert same_url.status_code == 409
    same_id = dapi.send(
        "POST",
        DOCS,
        admin,
        json={"source_id": source_id, "title": "T", "document_type": "guide", "external_id": "s1e1"},
    )
    assert same_id.status_code == 409
    other_source = _source(dapi, admin)
    _document(dapi, admin, other_source, external_id="s1e1")  # external ids are unique per source only


def test_parent_must_belong_to_the_same_source(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin = setup["admin"]
    other = _document(dapi, admin, _source(dapi, admin))
    bad = dapi.send(
        "POST",
        DOCS,
        admin,
        json={
            "source_id": setup["source_id"],
            "title": "Child",
            "document_type": "guide",
            "parent_document_id": other["id"],
        },
    )
    assert bad.status_code == 422
    child = _document(dapi, admin, setup["source_id"], title="Child", parent_document_id=setup["doc_id"])
    assert child["parent_document_id"] == setup["doc_id"]


# --- RBAC ----------------------------------------------------------------------------------------


def test_anonymous_requests_are_rejected(dapi: ApiHelper) -> None:
    some, version = uuid.uuid4(), uuid.uuid4()
    for method, path in [
        ("POST", DOCS),
        ("GET", DOCS),
        ("GET", f"{DOCS}/{some}"),
        ("PATCH", f"{DOCS}/{some}"),
        ("POST", f"{DOCS}/{some}/archive"),
        ("POST", f"{DOCS}/{some}/upload"),
        ("GET", f"{DOCS}/{some}/versions"),
        ("GET", f"{DOCS}/{some}/versions/{version}"),
        ("GET", f"{DOCS}/{some}/versions/{version}/content"),
        ("POST", f"{DOCS}/{some}/versions/{version}/submit"),
        ("POST", f"{DOCS}/{some}/versions/{version}/decision"),
        ("GET", f"{DOCS}/{some}/versions/{version}/approvals"),
    ]:
        assert dapi.client.request(method, path).status_code == 401, (method, path)


@pytest.mark.parametrize("role", ["coach", "member"])
def test_roles_without_knowledge_manage_are_forbidden(
    setup: dict[str, Any], dapi: ApiHelper, role: str
) -> None:
    doc_id = setup["doc_id"]
    version_id = _upload(dapi, setup["admin"], doc_id, kms_files.pdf()).json()["version"]["id"]
    token = _token(dapi, role)
    files_before = _stored_files(Path(dapi.app.state.settings.STORAGE_LOCAL_ROOT))

    assert (
        dapi.send(
            "POST",
            DOCS,
            token,
            json={"source_id": setup["source_id"], "title": "T", "document_type": "guide"},
        ).status_code
        == 403
    )
    assert dapi.get(DOCS, token).status_code == 403
    assert dapi.get(f"{DOCS}/{doc_id}", token).status_code == 403
    assert dapi.send("PATCH", f"{DOCS}/{doc_id}", token, json={"title": "x"}).status_code == 403
    assert dapi.send("POST", f"{DOCS}/{doc_id}/archive", token).status_code == 403
    assert _upload(dapi, token, doc_id, kms_files.pdf(b"other")).status_code == 403
    assert dapi.get(f"{DOCS}/{doc_id}/versions", token).status_code == 403
    assert dapi.get(f"{DOCS}/{doc_id}/versions/{version_id}/content", token).status_code == 403
    assert (
        dapi.send("POST", f"{DOCS}/{doc_id}/versions/{version_id}/submit", token, json={}).status_code == 403
    )
    assert (
        dapi.send(
            "POST", f"{DOCS}/{doc_id}/versions/{version_id}/decision", token, json={"decision": "approved"}
        ).status_code
        == 403
    )
    assert _stored_files(Path(dapi.app.state.settings.STORAGE_LOCAL_ROOT)) == files_before


def test_admin_can_manage_but_cannot_approve(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    version_id = _upload(dapi, admin, doc_id, kms_files.pdf()).json()["version"]["id"]
    assert (
        dapi.send("POST", f"{DOCS}/{doc_id}/versions/{version_id}/submit", admin, json={}).status_code == 200
    )

    for decision in ["approved", "rejected", "changes_requested"]:
        response = dapi.send(
            "POST",
            f"{DOCS}/{doc_id}/versions/{version_id}/decision",
            admin,
            json={"decision": decision, "comment": "x"},
        )
        assert response.status_code == 403
    assert (
        dapi.scalar("SELECT status FROM knowledge_document_versions WHERE id = :id", id=version_id)
        == "pending_approval"
    )


# --- Listing and retrieval ------------------------------------------------------------------------


def test_list_filters_search_sort_and_pagination(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, source_id = setup["admin"], setup["source_id"]
    other_source = _source(dapi, admin)
    _document(dapi, admin, source_id, title="Alpha 100%", document_type="faq")
    _document(dapi, admin, source_id, title="Beta_guide", sensitivity_level="public")
    _document(dapi, admin, other_source, title="Gamma", document_type="transcript")

    def titles(**params: Any) -> list[str]:
        response = dapi.get(DOCS, admin, params=params)
        assert response.status_code == 200, response.text
        return [d["title"] for d in response.json()["items"]]

    assert titles(sort="title", order="asc") == ["Alpha 100%", "Beta_guide", "Gamma", "Owner FAQ"]
    page = dapi.get(DOCS, admin, params={"page_size": 2, "page": 2, "sort": "title", "order": "asc"}).json()
    assert (
        page["total"] == 4
        and page["page_size"] == 2
        and [d["title"] for d in page["items"]] == ["Gamma", "Owner FAQ"]
    )
    assert dapi.get(DOCS, admin, params={"page": 99}).json()["items"] == []
    assert titles(search="100%") == ["Alpha 100%"] and titles(search="a_g") == ["Beta_guide"]
    assert sorted(titles(source_id=other_source)) == ["Gamma"]
    assert titles(document_type="faq") == ["Alpha 100%"]
    assert titles(sensitivity_level="public") == ["Beta_guide"]
    assert len(titles(status="discovered")) == 4 and titles(status="active") == []

    summary = page["items"][0]
    assert "metadata" not in summary and "storage_key" not in str(page)


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page_size": 101},
        {"page_size": 0},
        {"sort": "storage_key"},
        {"status": "deleted"},
        {"source_id": "x"},
        {"search": ""},
    ],
)
def test_list_rejects_invalid_parameters(
    setup: dict[str, Any], dapi: ApiHelper, params: dict[str, Any]
) -> None:
    assert dapi.get(DOCS, setup["admin"], params=params).status_code == 422


def test_get_document_errors(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin = setup["admin"]
    assert dapi.get(f"{DOCS}/{setup['doc_id']}", admin).json() == setup["document"]
    assert dapi.get(f"{DOCS}/{uuid.uuid4()}", admin).status_code == 404
    assert dapi.get(f"{DOCS}/not-a-uuid", admin).status_code == 422


# --- Metadata updates ----------------------------------------------------------------------------


def test_patch_permitted_fields_and_audit(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    response = dapi.send(
        "PATCH", f"{DOCS}/{doc_id}", admin, json={"title": "Owner FAQ 2026", "metadata": {"pages": 3}}
    )

    assert response.status_code == 200, response.text
    assert response.json()["title"] == "Owner FAQ 2026" and response.json()["metadata"] == {"pages": 3}
    action, new = _audit(dapi, doc_id)[-1]
    assert action == "document.updated" and new == {"title": "Owner FAQ 2026", "metadata": {"pages": 3}}
    noop = dapi.send("PATCH", f"{DOCS}/{doc_id}", admin, json={"title": "Owner FAQ 2026"})
    assert noop.status_code == 200 and len(_audit(dapi, doc_id)) == 2


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "active"},
        {"source_id": str(uuid.uuid4())},
        {"current_version_id": str(uuid.uuid4())},
        {"parent_document_id": str(uuid.uuid4())},
        {"archived_at": "2026-01-01T00:00:00Z"},
        {"created_by_id": str(uuid.uuid4())},
        {"storage_key": "documents/x"},
        {"unknown": 1},
        {"title": None},
        {"sensitivity_level": None},
        {"language": "fr"},  # English-only platform (Stage 3.8.2)
        {"language": "es-MX"},
        {"canonical_url": "http://10.0.0.1/"},
        {"canonical_url": "https://example.com/?api_key=SECRETVALUE"},
    ],
)
def test_patch_rejects_protected_unknown_and_unsafe(
    setup: dict[str, Any], dapi: ApiHelper, payload: dict[str, Any]
) -> None:
    response = dapi.send("PATCH", f"{DOCS}/{setup['doc_id']}", setup["admin"], json=payload)
    assert response.status_code == 422, response.text
    assert "SECRETVALUE" not in response.text
    assert dapi.get(f"{DOCS}/{setup['doc_id']}", setup["admin"]).json() == setup["document"]


def test_lowering_sensitivity_requires_approver(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, owner, doc_id = setup["admin"], setup["owner"], setup["doc_id"]  # starts "internal"

    assert (
        dapi.send("PATCH", f"{DOCS}/{doc_id}", admin, json={"sensitivity_level": "restricted"}).status_code
        == 200
    )
    lowered = dapi.send("PATCH", f"{DOCS}/{doc_id}", admin, json={"sensitivity_level": "public"})
    assert lowered.status_code == 403
    assert (
        dapi.scalar("SELECT sensitivity_level FROM knowledge_documents WHERE id = :id", id=doc_id)
        == "restricted"
    )
    assert (
        dapi.send("PATCH", f"{DOCS}/{doc_id}", owner, json={"sensitivity_level": "public"}).status_code == 200
    )


def test_patch_with_stale_etag_is_412(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    etag = dapi.get(f"{DOCS}/{doc_id}", admin).headers["ETag"]
    headers = {"Authorization": f"Bearer {admin}", "If-Match": etag}
    assert dapi.client.patch(f"{DOCS}/{doc_id}", json={"title": "One"}, headers=headers).status_code == 200
    stale = dapi.client.patch(f"{DOCS}/{doc_id}", json={"title": "Two"}, headers=headers)
    assert stale.status_code == 412


def test_metadata_edits_preserve_versions_and_approval(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, owner, doc_id = setup["admin"], setup["owner"], setup["doc_id"]
    version = _upload(dapi, admin, doc_id, kms_files.pdf()).json()["version"]
    dapi.send("POST", f"{DOCS}/{doc_id}/versions/{version['id']}/submit", admin, json={})
    dapi.send(
        "POST", f"{DOCS}/{doc_id}/versions/{version['id']}/decision", owner, json={"decision": "approved"}
    )

    dapi.send("PATCH", f"{DOCS}/{doc_id}", admin, json={"title": "Renamed", "document_type": "faq"})

    after = dapi.get(f"{DOCS}/{doc_id}/versions/{version['id']}", admin).json()
    assert after["status"] == "approved" and after["content_hash"] == version["content_hash"]


# --- Upload: success paths -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "filename", "mime"),
    [
        (kms_files.pdf(), "faq.pdf", "application/pdf"),
        (
            kms_files.docx(),
            "faq.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (kms_files.txt(), "faq.txt", "text/plain"),
    ],
)
def test_upload_creates_a_registered_version(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path, data: bytes, filename: str, mime: str
) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    temp_before = _temp_uploads()

    response = _upload(dapi, admin, doc_id, data, filename, params={"change_summary": "First upload"})

    assert response.status_code == 201, response.text
    version = response.json()["version"]
    assert version["version_number"] == 1 and version["status"] == "registered"
    assert version["approval_status"] == "pending" and version["approved_at"] is None
    assert version["content_hash"] == hashlib.sha256(data).hexdigest()
    assert version["file_size_bytes"] == len(data) and version["mime_type"] == mime
    assert version["original_filename"] == filename and version["has_file"] is True
    assert version["scan_status"] == "not_scanned" and version["change_summary"] == "First upload"
    assert response.json()["same_content_document_ids"] == []
    assert "storage" not in response.text and "documents/" not in response.text  # no internal key or path

    stored = _stored_files(storage_root)
    assert len(stored) == 1 and stored[0].read_bytes() == data
    key = dapi.scalar("SELECT storage_key FROM knowledge_document_versions WHERE id = :id", id=version["id"])
    assert key.startswith(f"documents/{doc_id}/") and key.endswith(f".{filename.rsplit('.', 1)[1]}")
    assert (
        dapi.scalar(
            "SELECT storage_provider FROM knowledge_document_versions WHERE id = :id", id=version["id"]
        )
        == "local"
    )
    document = dapi.get(f"{DOCS}/{doc_id}", admin).json()
    assert document["status"] == "registered" and document["current_version_id"] is None  # not active
    assert [a for a, _ in _audit(dapi, doc_id)][-1] == "document.upload_accepted"
    assert [a for a, _ in _audit(dapi, version["id"])] == ["version.registered"]
    assert _temp_uploads() <= temp_before  # temp file removed


def test_new_upload_adds_a_version_and_keeps_history(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path
) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    first = _upload(dapi, admin, doc_id, kms_files.pdf(b"v1")).json()["version"]
    second = _upload(dapi, admin, doc_id, kms_files.pdf(b"v2")).json()["version"]

    assert (first["version_number"], second["version_number"]) == (1, 2)
    listing = dapi.get(f"{DOCS}/{doc_id}/versions", admin).json()
    assert listing["total"] == 2 and [v["version_number"] for v in listing["items"]] == [2, 1]
    assert len(_stored_files(storage_root)) == 2


def test_duplicate_upload_is_refused_without_overwriting(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path
) -> None:
    admin, owner, doc_id = setup["admin"], setup["owner"], setup["doc_id"]
    data = kms_files.pdf()
    first = _upload(dapi, admin, doc_id, data).json()["version"]
    dapi.send("POST", f"{DOCS}/{doc_id}/versions/{first['id']}/submit", admin, json={})
    dapi.send(
        "POST", f"{DOCS}/{doc_id}/versions/{first['id']}/decision", owner, json={"decision": "approved"}
    )

    again = _upload(dapi, admin, doc_id, data, "renamed-copy.pdf")

    assert again.status_code == 409 and "version 1" in again.text
    assert (
        dapi.scalar("SELECT count(*) FROM knowledge_document_versions WHERE document_id = :id", id=doc_id)
        == 1
    )
    assert len(_stored_files(storage_root)) == 1
    approved = dapi.get(f"{DOCS}/{doc_id}/versions/{first['id']}", admin).json()
    assert approved["status"] == "approved" and approved["original_filename"] == "faq.pdf"


def test_same_bytes_in_another_document_are_reported_not_merged(
    setup: dict[str, Any], dapi: ApiHelper
) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    other = _document(dapi, admin, setup["source_id"], title="Copy")
    data = kms_files.txt("shared content\n")
    _upload(dapi, admin, doc_id, data, "a.txt")

    response = _upload(dapi, admin, other["id"], data, "b.txt")

    assert response.status_code == 201
    assert response.json()["same_content_document_ids"] == [doc_id]
    assert dapi.scalar("SELECT count(*) FROM knowledge_documents") == 2


def test_client_checksum_is_verified(setup: dict[str, Any], dapi: ApiHelper, storage_root: Path) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    data = kms_files.pdf()
    bad = _upload(dapi, admin, doc_id, data, **{"X-Content-SHA256": "0" * 64})
    assert bad.status_code == 422 and _stored_files(storage_root) == []
    good = _upload(
        dapi, admin, doc_id, data, **{"X-Content-SHA256": hashlib.sha256(data).hexdigest().upper()}
    )
    assert good.status_code == 201


def test_declared_content_type_is_ignored(setup: dict[str, Any], dapi: ApiHelper) -> None:
    response = _upload(
        dapi, setup["admin"], setup["doc_id"], kms_files.txt(), "notes.txt", content_type="application/pdf"
    )
    assert response.status_code == 201 and response.json()["version"]["mime_type"] == "text/plain"


# --- Upload: security ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "filename", "status", "reason"),
    [
        (b"x" * (MAX_BYTES + 1), "big.txt", 413, "too_large"),
        (kms_files.EXECUTABLE, "invoice.pdf", 422, "type_mismatch"),  # MIME spoofing
        (kms_files.pdf(), "faq.txt", 422, "type_mismatch"),
        (kms_files.pdf(), "faq.pdf.exe", 422, "unsupported_type"),  # double extension
        (kms_files.pdf(), "macro.docm", 422, "unsupported_type"),
        (b"", "empty.pdf", 422, "empty"),
        (kms_files.pdf()[:30], "cut.pdf", 422, "truncated"),
        (kms_files.docx()[:-25], "cut.docx", 422, "truncated"),
        (kms_files.docx(parts={"word/vbaProject.bin": b"x"}), "macro.docx", 422, "macro"),
        (
            kms_files.docx(parts={"word/media/bomb.bin": b"\x00" * (4 * 1024 * 1024)}),
            "bomb.docx",
            422,
            "archive_limits",
        ),
        (b"text\x00with nul", "bad.txt", 422, "invalid_text"),
    ],
)
def test_unsafe_uploads_are_rejected_and_nothing_is_stored(
    setup: dict[str, Any],
    dapi: ApiHelper,
    storage_root: Path,
    data: bytes,
    filename: str,
    status: int,
    reason: str | None,
) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    temp_before = _temp_uploads()

    response = _upload(dapi, admin, doc_id, data, filename)

    assert response.status_code == status, response.text
    assert _stored_files(storage_root) == []
    assert dapi.scalar("SELECT count(*) FROM knowledge_document_versions") == 0
    assert _temp_uploads() <= temp_before
    action, new = _audit(dapi, doc_id)[-1]
    assert action == "document.upload_rejected"
    if reason is not None:
        assert new["reason"] == reason


def test_oversized_declared_length_is_refused_before_reading(setup: dict[str, Any], dapi: ApiHelper) -> None:
    response = _upload(dapi, setup["admin"], setup["doc_id"], b"x" * (MAX_BYTES + 10), "big.txt")
    assert response.status_code == 413 and response.json()["error"]["code"] == "payload_too_large"


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("../../../etc/passwd.txt", "passwd.txt"),
        ("..%2F..%2Fsecret.txt", "secret.txt"),
        ("C:\\Windows\\System32\\notes.txt", "notes.txt"),
        ("<img src=x onerror=alert(1)>.txt", "_img src=x onerror=alert(1)_.txt"),
        ("CON.txt", "_CON.txt"),
        ("caf%C3%A9.txt", "café.txt"),
    ],
)
def test_malicious_filenames_are_neutralised(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path, raw: str, stored: str
) -> None:
    response = _upload(dapi, setup["admin"], setup["doc_id"], kms_files.txt(f"for {stored}\n"), raw)

    assert response.status_code == 201, response.text
    assert response.json()["version"]["original_filename"] == stored
    files = _stored_files(storage_root)
    assert len(files) == 1 and files[0].resolve().is_relative_to(storage_root.resolve())
    assert stored not in str(files[0]) and "passwd" not in str(files[0])  # key is generated, not the name


@pytest.mark.parametrize("filename", [None, "", "...", "%ff.txt"])
def test_missing_or_unusable_filename_is_rejected(
    setup: dict[str, Any], dapi: ApiHelper, filename: str | None
) -> None:
    response = _upload(dapi, setup["admin"], setup["doc_id"], kms_files.txt(), filename)
    assert response.status_code == 422


def test_interrupted_upload_is_rejected_and_cleaned(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path
) -> None:
    """The client announces more bytes than it sends (a dropped connection looks the same)."""
    temp_before = _temp_uploads()

    def body() -> Any:
        yield kms_files.pdf()[:40]

    response = dapi.client.post(
        f"{DOCS}/{setup['doc_id']}/upload",
        content=body(),
        headers={
            "Authorization": f"Bearer {setup['admin']}",
            "X-Filename": "faq.pdf",
            "Content-Length": "5000",
        },
    )

    assert response.status_code == 400 and response.json()["error"]["code"] == "upload_incomplete"
    assert _stored_files(storage_root) == [] and _temp_uploads() <= temp_before
    assert _audit(dapi, setup["doc_id"])[-1][1]["reason"] == "incomplete"


def test_uploads_respect_document_and_source_state(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path
) -> None:
    admin = setup["admin"]
    assert _upload(dapi, admin, str(uuid.uuid4()), kms_files.pdf()).status_code == 404

    reference_only = _document(dapi, admin, _source(dapi, admin, ingestion_method="reference_only"))
    assert _upload(dapi, admin, reference_only["id"], kms_files.pdf()).status_code == 409

    rejected_source = _source(dapi, admin)
    doc = _document(dapi, admin, rejected_source)
    dapi.scalar(
        "UPDATE knowledge_sources SET status = 'rejected' WHERE id = :id RETURNING 1", id=rejected_source
    )
    assert _upload(dapi, admin, doc["id"], kms_files.pdf()).status_code == 409

    assert dapi.send("POST", f"{DOCS}/{setup['doc_id']}/archive", admin).status_code == 200
    assert _upload(dapi, admin, setup["doc_id"], kms_files.pdf()).status_code == 409
    assert _stored_files(storage_root) == []


def test_failed_database_step_removes_the_stored_object(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.knowledge import service

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("database went away")

    monkeypatch.setattr(service, "register_version", broken)
    dapi.client.raise_server_exceptions = False
    response = _upload(dapi, setup["admin"], setup["doc_id"], kms_files.pdf())

    assert response.status_code == 500
    assert _stored_files(storage_root) == []  # compensating delete ran
    assert dapi.scalar("SELECT count(*) FROM knowledge_document_versions") == 0


# --- Versions and download -----------------------------------------------------------------------


def test_versions_are_scoped_to_their_document(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    version_id = _upload(dapi, admin, doc_id, kms_files.pdf()).json()["version"]["id"]
    other = _document(dapi, admin, setup["source_id"], title="Other")

    assert dapi.get(f"{DOCS}/{doc_id}/versions/{version_id}", admin).status_code == 200
    assert dapi.get(f"{DOCS}/{other['id']}/versions/{version_id}", admin).status_code == 404
    assert dapi.get(f"{DOCS}/{other['id']}/versions/{version_id}/content", admin).status_code == 404
    assert dapi.get(f"{DOCS}/{doc_id}/versions/{uuid.uuid4()}", admin).status_code == 404
    assert dapi.get(f"{DOCS}/{uuid.uuid4()}/versions", admin).status_code == 404


def test_download_returns_exact_bytes_as_attachment(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    data = kms_files.pdf(b"review me")
    # Header values are ASCII: non-ASCII names are percent-encoded by the client.
    version = _upload(dapi, admin, doc_id, data, "Owner%20FAQ%20%C3%A9.pdf").json()["version"]

    response = dapi.get(f"{DOCS}/{doc_id}/versions/{version['id']}/content", admin)

    assert response.status_code == 200 and response.content == data
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"].startswith('attachment; filename="Owner FAQ _.pdf"')
    assert "filename*=UTF-8''Owner%20FAQ%20%C3%A9.pdf" in response.headers["content-disposition"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-sha256"] == version["content_hash"]
    assert _audit(dapi, version["id"])[-1][0] == "version.downloaded"


def test_tampered_or_missing_files_are_not_served(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path
) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    version = _upload(dapi, admin, doc_id, kms_files.txt("original\n"), "a.txt").json()["version"]
    path = _stored_files(storage_root)[0]

    path.write_bytes(b"tampered\n")  # same length, different bytes
    tampered = dapi.get(f"{DOCS}/{doc_id}/versions/{version['id']}/content", admin)
    assert tampered.status_code == 500 and tampered.json()["error"]["code"] == "file_integrity_error"
    assert b"tampered" not in tampered.content

    path.unlink()
    missing = dapi.get(f"{DOCS}/{doc_id}/versions/{version['id']}/content", admin)
    assert missing.status_code == 404
    assert [a for a, _ in _audit(dapi, version["id"])].count("version.integrity_failed") == 2


# --- Approval workflow ----------------------------------------------------------------------------


def test_review_workflow_reuses_stage_3_1_approvals(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, owner, doc_id = setup["admin"], setup["owner"], setup["doc_id"]
    vid = _upload(dapi, admin, doc_id, kms_files.pdf()).json()["version"]["id"]
    base = f"{DOCS}/{doc_id}/versions/{vid}"

    def decide(decision: str, comment: str = "") -> Any:
        return dapi.send("POST", f"{base}/decision", owner, json={"decision": decision, "comment": comment})

    assert decide("approved").status_code == 409  # not submitted yet
    assert (
        dapi.send("POST", f"{base}/submit", admin, json={"comment": "Please review"}).json()["status"]
        == "pending_approval"
    )
    assert decide("changes_requested").status_code == 422  # reason required
    assert decide("changes_requested", "Fix page 2").json()["status"] == "registered"
    assert dapi.send("POST", f"{base}/submit", admin, json={}).status_code == 200
    approved = decide("approved", "Looks right")
    assert approved.status_code == 200
    body = approved.json()
    assert body["status"] == "approved" and body["approval_status"] == "approved" and body["approved_by_id"]
    assert decide("rejected", "late").status_code == 409  # already decided

    history = dapi.get(f"{base}/approvals", admin).json()
    assert [h["status"] for h in history] == ["pending", "changes_requested", "pending", "approved"]
    assert [h["comment"] for h in history] == ["Please review", "Fix page 2", "", "Looks right"]

    # Approved is not active: nothing becomes retrievable without ingestion and activation.
    document = dapi.get(f"{DOCS}/{doc_id}", admin).json()
    assert document["status"] == "registered" and document["current_version_id"] is None
    # Stage 3.7 activation refuses a version that is not indexed and verified in Qdrant.
    assert dapi.send("POST", f"{base}/activate", owner).status_code == 409
    assert dapi.get(f"{DOCS}/{doc_id}", admin).json()["current_version_id"] is None


def test_rejection_requires_reason_and_is_final(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, owner, doc_id = setup["admin"], setup["owner"], setup["doc_id"]
    vid = _upload(dapi, admin, doc_id, kms_files.pdf()).json()["version"]["id"]
    base = f"{DOCS}/{doc_id}/versions/{vid}"
    dapi.send("POST", f"{base}/submit", admin, json={})

    assert dapi.send("POST", f"{base}/decision", owner, json={"decision": "rejected"}).status_code == 422
    assert (
        dapi.send(
            "POST", f"{base}/decision", owner, json={"decision": "rejected", "comment": "r" * 501}
        ).status_code
        == 422
    )
    rejected = dapi.send(
        "POST", f"{base}/decision", owner, json={"decision": "rejected", "comment": "Wrong file"}
    )
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert dapi.send("POST", f"{base}/submit", admin, json={}).status_code == 409
    assert dapi.send("POST", f"{base}/decision", owner, json={"decision": "approved"}).status_code == 409
    # Rejected versions stay downloadable for audit by managers.
    assert dapi.get(f"{base}/content", admin).status_code == 200


def test_unknown_decisions_and_cross_document_ids(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, owner, doc_id = setup["admin"], setup["owner"], setup["doc_id"]
    vid = _upload(dapi, admin, doc_id, kms_files.pdf()).json()["version"]["id"]
    other = _document(dapi, admin, setup["source_id"], title="Other")

    assert (
        dapi.send(
            "POST", f"{DOCS}/{doc_id}/versions/{vid}/decision", owner, json={"decision": "active"}
        ).status_code
        == 422
    )
    assert dapi.send("POST", f"{DOCS}/{other['id']}/versions/{vid}/submit", admin, json={}).status_code == 404
    assert (
        dapi.send(
            "POST", f"{DOCS}/{other['id']}/versions/{vid}/decision", owner, json={"decision": "approved"}
        ).status_code
        == 404
    )


def test_archived_document_freezes_review_and_keeps_history(setup: dict[str, Any], dapi: ApiHelper) -> None:
    admin, owner, doc_id = setup["admin"], setup["owner"], setup["doc_id"]
    vid = _upload(dapi, admin, doc_id, kms_files.pdf()).json()["version"]["id"]
    dapi.send("POST", f"{DOCS}/{doc_id}/versions/{vid}/submit", admin, json={})

    archived = dapi.send("POST", f"{DOCS}/{doc_id}/archive", admin)
    assert (
        archived.status_code == 200
        and archived.json()["status"] == "archived"
        and archived.json()["archived_at"]
    )
    assert (
        dapi.send(
            "POST", f"{DOCS}/{doc_id}/versions/{vid}/decision", owner, json={"decision": "approved"}
        ).status_code
        == 409
    )
    assert dapi.send("PATCH", f"{DOCS}/{doc_id}", admin, json={"title": "x"}).status_code == 409
    assert dapi.get(f"{DOCS}/{doc_id}/versions", admin).json()["total"] == 1  # nothing deleted
    assert "document.archived" in [a for a, _ in _audit(dapi, doc_id)]
    assert dapi.send("POST", f"{DOCS}/{uuid.uuid4()}/archive", admin).status_code == 404


def test_superseded_versions_are_never_retrievable_by_agents(setup: dict[str, Any], dapi: ApiHelper) -> None:
    """Only an active version's chunks reach agents (Stage 3.1 rule); uploads never change that."""
    admin, doc_id = setup["admin"], setup["doc_id"]
    _upload(dapi, admin, doc_id, kms_files.pdf(b"v1"))
    _upload(dapi, admin, doc_id, kms_files.pdf(b"v2"))
    assert dapi.scalar("SELECT count(*) FROM knowledge_document_versions WHERE status = 'active'") == 0
    assert dapi.scalar("SELECT count(*) FROM knowledge_chunks") == 0
    assert dapi.scalar("SELECT count(*) FROM knowledge_agent_access") == 0
    assert dapi.scalar("SELECT count(*) FROM knowledge_agents WHERE is_active") == 0


# --- Audit hygiene -------------------------------------------------------------------------------


def test_audit_never_contains_content_keys_or_secrets(
    setup: dict[str, Any], dapi: ApiHelper, storage_root: Path
) -> None:
    admin, doc_id = setup["admin"], setup["doc_id"]
    _upload(dapi, admin, doc_id, kms_files.txt("SECRETCONTENT do not log\n"), "notes.txt")
    _upload(dapi, admin, doc_id, b"x" * (MAX_BYTES + 1), "big.txt")
    key = dapi.scalar("SELECT storage_key FROM knowledge_document_versions LIMIT 1")

    for column in ["new_values", "old_values"]:
        assert (
            dapi.scalar(
                f"SELECT count(*) FROM knowledge_audit_logs WHERE {column}::text LIKE '%SECRETCONTENT%'"
            )
            == 0
        )
        assert (
            dapi.scalar(
                f"SELECT count(*) FROM knowledge_audit_logs WHERE {column}::text LIKE :k", k=f"%{key}%"
            )
            == 0
        )
        assert (
            dapi.scalar(
                f"SELECT count(*) FROM knowledge_audit_logs WHERE {column}::text LIKE :r",
                r=f"%{storage_root.name}%",
            )
            == 0
        )
