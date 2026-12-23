"""Stage 3.5 extraction service and worker on the local test database.

Storage is a per-test temporary directory; DNS and HTTP are mocked (no network); most tests
run the extraction logic in-process through ``sandbox.run_request`` for speed, and a few go
through the real child-process sandbox. Covers: eligibility, idempotent reuse, reprocessing
history, storage tampering, malformed inputs, retries, leases (heartbeat, takeover, cancel),
page fetching rules and the database constraints.
"""

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError
from app.database.session import Database
from app.integrations.storage.local import LocalFileStorage
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.crawling import service as crawl_service
from app.modules.crawling.models import WebsiteCrawlPage
from app.modules.crawling.schemas import CrawlConfigUpdate
from app.modules.crawling.scope import url_hash
from app.modules.extraction import service as extraction_service
from app.modules.extraction.models import KnowledgeExtraction
from app.modules.extraction.runner import SandboxLimits, run_sandboxed
from app.modules.extraction.types import ExtractionContext, ExtractionFailed
from app.modules.extraction.worker import ExtractionWorker
from app.modules.ingestion.models import IngestionJob, IngestionJobEvent
from app.modules.knowledge import service as knowledge_service
from app.modules.knowledge.constants import ApprovalStatus
from app.modules.knowledge.models import KnowledgeDocumentVersion
from app.modules.knowledge.url_validation import UrlValidator
from tests.crawl_helpers import PUBLIC_IP, FakeDns, FakeWeb
from tests.extraction_files import build_docx, build_pdf, docx_with_doctype, inprocess
from tests.integration.kms_fixtures import READER, make_actor, make_document, make_source

pytestmark = [pytest.mark.postgres, pytest.mark.anyio]

MIME = {
    "txt": "text/plain",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
ARCHIVE_DOCUMENT = "UPDATE knowledge_documents SET status = 'archived', archived_at = now() WHERE id = :id"
TEXT = b"Coaching notes.\n\nThe second paragraph has enough words to be a real paragraph of text."


@dataclass
class Env:
    db: Database
    root: Path
    actor: AuthenticatedUser
    dns: FakeDns = field(default_factory=lambda: FakeDns({"example.com": [PUBLIC_IP]}))
    web: FakeWeb = field(default_factory=FakeWeb)

    @property
    def storage(self) -> LocalFileStorage:
        return LocalFileStorage(self.root)

    def worker(self, worker_id: str = "worker-a", **kwargs: Any) -> ExtractionWorker:
        options: dict[str, Any] = {
            "worker_id": worker_id,
            "transport_factory": self.web.transport,
            "run_sandbox": inprocess,
            "retry_base_seconds": 60,
        } | kwargs
        return ExtractionWorker(self.db.session_factory, self.storage, UrlValidator(self.dns), **options)

    async def sql(self, statement: str, **params: Any) -> Any:
        async with self.db.session_factory() as session:
            result = await session.execute(text(statement), params)
            await session.commit()
            return result

    async def scalar(self, statement: str, **params: Any) -> Any:
        return (await self.sql(statement, **params)).scalar()

    async def get(self, model: Any, ident: uuid.UUID) -> Any:
        async with self.db.session_factory() as session:
            return await session.get(model, ident)

    async def extractions(self, **where: Any) -> list[KnowledgeExtraction]:
        async with self.db.session_factory() as session:
            statement = select(KnowledgeExtraction).order_by(KnowledgeExtraction.created_at)
            for key, value in where.items():
                statement = statement.where(getattr(KnowledgeExtraction, key) == value)
            return list(await session.scalars(statement))

    async def events(self, job_id: uuid.UUID) -> list[IngestionJobEvent]:
        async with self.db.session_factory() as session:
            rows = await session.scalars(
                select(IngestionJobEvent)
                .where(IngestionJobEvent.job_id == job_id)
                .order_by(IngestionJobEvent.created_at, IngestionJobEvent.id)
            )
            return list(rows)

    async def audit(self, entity_id: uuid.UUID) -> list[str]:
        rows = await self.sql(
            "SELECT action FROM knowledge_audit_logs WHERE entity_id = :id ORDER BY created_at, id",
            id=entity_id,
        )
        return [r[0] for r in rows]

    async def version(
        self, data: bytes = TEXT, fmt: str = "txt", *, approve: bool = True
    ) -> tuple[uuid.UUID, uuid.UUID]:
        async with self.db.session_factory() as session:
            source = await make_source(session, source_type="document")
            document = await make_document(session, source.id)
            key = f"documents/{document.id}/{uuid.uuid4().hex}.{fmt}"
            staged = self.root.parent / f"staged-{uuid.uuid4().hex}"
            staged.write_bytes(data)
            await self.storage.put_object(key, staged, content_type=MIME[fmt])
            version = await knowledge_service.register_version(
                session,
                self.actor,
                document.id,
                content_hash=hashlib.sha256(data).hexdigest(),
                stored_file=knowledge_service.StoredFile(
                    storage_provider="local", storage_key=key, mime_type=MIME[fmt], file_size_bytes=len(data)
                ),
            )
            version.metadata_ = {"scan_status": "not_scanned", "detected_format": fmt}
            if approve:
                await knowledge_service.submit_for_approval(session, self.actor, version.id)
                await knowledge_service.decide_approval(
                    session, self.actor, version.id, ApprovalStatus.APPROVED
                )
            await session.commit()
            return document.id, version.id

    async def request(self, document_id: uuid.UUID, version_id: uuid.UUID, **kwargs: Any) -> uuid.UUID:
        async with self.db.session_factory() as session:
            job = await extraction_service.request_version_extraction(
                session, self.actor, document_id, version_id, **kwargs
            )
            return job.id

    async def change(self, job_id: uuid.UUID, action: str) -> IngestionJob:
        async with self.db.session_factory() as session:
            return await extraction_service.change_job(session, self.actor, job_id, action)  # type: ignore[arg-type]

    def objects(self) -> list[Path]:
        folder = self.root / "extractions"
        return sorted(p for p in folder.rglob("*") if p.is_file()) if folder.exists() else []


@pytest.fixture
async def env(kms_db: Database, tmp_path: Path) -> Env:
    async with kms_db.session_factory() as session:
        actor = await make_actor(session)
        await session.commit()
    root = tmp_path / "storage"
    root.mkdir()
    return Env(kms_db, root, actor)


# --- Happy paths ---------------------------------------------------------------------------------


async def test_version_extraction_end_to_end_through_the_real_sandbox(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    worker = env.worker(run_sandbox=run_sandboxed, sandbox=SandboxLimits(timeout_seconds=60))
    assert await worker.run_once() == job_id

    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded" and job.lease_expires_at is None and job.error_code is None
    (row,) = await env.extractions(version_id=version_id)
    assert job.result_summary["extraction_id"] == str(row.id)
    assert (row.status, row.input_kind, row.input_format, row.extractor) == (
        "succeeded",
        "document_version",
        "txt",
        "txt",
    )
    assert row.input_sha256 == hashlib.sha256(TEXT).hexdigest() and row.input_size == len(TEXT)
    assert row.normalizer_version and row.quality_version and row.engine
    assert row.document_id == doc_id and row.job_id == job_id

    # Outputs are private objects under generated keys, verifiable by checksum.
    raw = (env.root / row.raw_text_key).read_bytes()
    normalized = (env.root / row.normalized_text_key).read_bytes()
    meta = json.loads((env.root / row.metadata_key).read_bytes())
    assert hashlib.sha256(raw).hexdigest() == row.raw_text_sha256 and len(raw) == row.raw_text_bytes
    assert hashlib.sha256(normalized).hexdigest() == row.normalized_text_sha256
    assert (
        raw.decode()
        == "Coaching notes.\n\nThe second paragraph has enough words to be a real paragraph of text.\n"
    )
    assert row.raw_text_key.startswith(f"extractions/{version_id}/")
    assert meta["provenance"]["input_sha256"] == row.input_sha256
    assert meta["provenance"]["version_id"] == str(version_id)
    assert meta["sections"][0] == {"kind": "paragraph", "text": "Coaching notes."}

    # Extraction never changes the version's lifecycle, approval or scan status.
    version = await env.get(KnowledgeDocumentVersion, version_id)
    assert (version.status, version.approval_status) == ("approved", "approved")
    assert version.metadata_["scan_status"] == "not_scanned"
    assert await env.scalar("SELECT count(*) FROM knowledge_chunks") == 0
    assert "extraction.completed" in await env.audit(version_id)
    statuses = [
        (e.from_status, e.to_status) for e in await env.events(job_id) if e.event_type == "status_changed"
    ]
    assert statuses == [("queued", "running"), ("running", "succeeded")]


@pytest.mark.parametrize(
    ("data", "fmt", "expected"),
    [
        (build_pdf(["Page one words here", "Page two words here"]), "pdf", "Page two words here"),
        (build_docx(), "docx", "# Coaching Guide"),
    ],
)
async def test_pdf_and_docx_versions(env: Env, data: bytes, fmt: str, expected: str) -> None:
    doc_id, version_id = await env.version(data, fmt)
    await env.request(doc_id, version_id)
    await env.worker().run_once()
    (row,) = await env.extractions(version_id=version_id)
    assert row.status == "succeeded" and row.input_format == fmt
    assert expected in (env.root / row.normalized_text_key).read_text(encoding="utf-8")
    if fmt == "pdf":
        assert row.page_count == 2


async def test_scanned_pdf_is_recorded_as_ocr_required(env: Env) -> None:
    doc_id, version_id = await env.version(build_pdf([None], image_pages=frozenset({0})), "pdf")
    job_id = await env.request(doc_id, version_id)
    await env.worker().run_once()
    (row,) = await env.extractions(version_id=version_id)
    assert row.status == "ocr_required"
    assert "ocr_required" in [w["code"] for w in row.quality["warnings"]]
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded" and job.result_summary["has_errors"] is True


# --- Eligibility, RBAC, duplicates ---------------------------------------------------------------


async def test_only_approved_eligible_versions_can_be_requested(env: Env) -> None:
    doc_id, version_id = await env.version(approve=False)
    with pytest.raises(ConflictError, match="approved"):
        await env.request(doc_id, version_id)
    doc_id, version_id = await env.version()
    await env.sql(ARCHIVE_DOCUMENT, id=doc_id)
    with pytest.raises(ConflictError, match="archived"):
        await env.request(doc_id, version_id)
    doc_id, version_id = await env.version()
    await env.sql(
        "UPDATE knowledge_sources SET status = 'rejected' WHERE id = "
        "(SELECT source_id FROM knowledge_documents WHERE id = :id)",
        id=doc_id,
    )
    with pytest.raises(ConflictError, match="rejected or archived"):
        await env.request(doc_id, version_id)


async def test_cross_document_and_unknown_versions_are_not_found(env: Env) -> None:
    doc_a, _ = await env.version()
    _, version_b = await env.version()
    with pytest.raises(NotFoundError):
        await env.request(doc_a, version_b)
    with pytest.raises(NotFoundError):
        await env.request(doc_a, uuid.uuid4())


async def test_extraction_requires_knowledge_manage(env: Env) -> None:
    doc_id, version_id = await env.version()
    async with env.db.session_factory() as session:
        reader = await make_actor(session, READER)
        with pytest.raises(PermissionDeniedError):
            await extraction_service.request_version_extraction(session, reader, doc_id, version_id)


async def test_repeated_submission_is_refused_while_a_job_is_active(env: Env) -> None:
    doc_id, version_id = await env.version()
    await env.request(doc_id, version_id)
    with pytest.raises(ConflictError, match="already"):
        await env.request(doc_id, version_id)
    # The database enforces it too, even without the service check.
    with pytest.raises(IntegrityError):
        await env.sql(
            "INSERT INTO ingestion_jobs (id, job_type, status, document_id, version_id, source_id) "
            "SELECT gen_random_uuid(), 'text_extraction', 'queued', document_id, version_id, source_id "
            "FROM ingestion_jobs LIMIT 1"
        )


async def test_pending_jobs_wait_until_started(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id, start=False)
    assert (await env.get(IngestionJob, job_id)).status == "pending"
    assert await env.worker().claim() is None
    await env.change(job_id, "start")
    assert await env.worker().run_once() == job_id


async def test_version_archived_after_queueing_fails_the_job(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    await env.sql(ARCHIVE_DOCUMENT, id=doc_id)
    await env.worker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "input_not_eligible")
    assert await env.extractions() == []


# --- Idempotency and history ---------------------------------------------------------------------


async def test_identical_reprocessing_reuses_the_existing_result(env: Env) -> None:
    doc_id, version_id = await env.version()
    await env.request(doc_id, version_id)
    await env.worker().run_once()
    objects = env.objects()
    second = await env.request(doc_id, version_id)
    await env.worker().run_once()
    job = await env.get(IngestionJob, second)
    (row,) = await env.extractions(version_id=version_id)
    assert job.status == "succeeded" and job.result_summary == {
        "extraction_id": str(row.id),
        "reused": True,
        "input_sha256": row.input_sha256,
    }
    assert env.objects() == objects  # nothing new stored
    assert "extraction.reused" in await env.audit(version_id)


@pytest.mark.parametrize("damage", ["deleted", "truncated"])
async def test_a_damaged_result_is_never_reused(env: Env, damage: str) -> None:
    """Regression: reuse used to check the database only, so a result whose stored objects were
    lost or damaged was handed out as "reused" forever. Now the job fails visibly instead."""
    doc_id, version_id = await env.version()
    await env.request(doc_id, version_id)
    await env.worker().run_once()
    (row,) = await env.extractions(version_id=version_id)
    target = env.root / row.normalized_text_key
    if damage == "deleted":
        target.unlink()
    else:
        target.write_bytes(target.read_bytes()[:-1])
    second = await env.request(doc_id, version_id)
    await env.worker().run_once()
    job = await env.get(IngestionJob, second)
    assert (job.status, job.error_code) == ("failed", "stored_result_missing")  # permanent: no retry
    assert "reused" not in job.result_summary
    assert [r.id for r in await env.extractions(version_id=version_id)] == [row.id]


async def test_new_normalizer_version_adds_history_and_keeps_old_results(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_id, version_id = await env.version()
    await env.request(doc_id, version_id)
    await env.worker().run_once()
    monkeypatch.setattr("app.modules.extraction.worker.NORMALIZER_VERSION", "9.9-test")
    await env.request(doc_id, version_id)
    await env.worker().run_once()
    first, second = await env.extractions(version_id=version_id)
    assert (first.normalizer_version, second.normalizer_version) != (second.normalizer_version,) * 2
    assert second.normalizer_version == "9.9-test"
    assert (env.root / first.raw_text_key).exists() and (env.root / second.raw_text_key).exists()


async def test_extraction_history_is_append_only(env: Env) -> None:
    doc_id, version_id = await env.version()
    await env.request(doc_id, version_id)
    await env.worker().run_once()
    (row,) = await env.extractions()
    with pytest.raises(DBAPIError, match="append-only"):
        await env.sql("UPDATE knowledge_extractions SET title = 'x' WHERE id = :id", id=row.id)
    with pytest.raises(DBAPIError, match="append-only"):
        await env.sql("DELETE FROM knowledge_extractions WHERE id = :id", id=row.id)


# --- Integrity and malicious inputs --------------------------------------------------------------


@pytest.mark.parametrize(
    "tampered",
    [
        TEXT.replace(b"Coaching", b"Tampered"),  # same size, different bytes
        TEXT.replace(b"Coaching", b"Cafe\xff\xfe\x00!"),  # same size, would also fail inspection
        TEXT + b" appended",  # different size
    ],
)
async def test_tampered_stored_file_is_refused_and_audited(env: Env, tampered: bytes) -> None:
    doc_id, version_id = await env.version()
    version = await env.get(KnowledgeDocumentVersion, version_id)
    (env.root / version.storage_key).write_bytes(tampered)
    job_id = await env.request(doc_id, version_id)
    await env.worker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code, job.retry_count) == ("failed", "integrity_failed", 0)
    assert await env.extractions() == []
    assert "version.integrity_failed" in await env.audit(version_id)


async def test_missing_stored_file_is_refused(env: Env) -> None:
    doc_id, version_id = await env.version()
    version = await env.get(KnowledgeDocumentVersion, version_id)
    (env.root / version.storage_key).unlink()
    job_id = await env.request(doc_id, version_id)
    await env.worker().run_once()
    assert (await env.get(IngestionJob, job_id)).error_code == "integrity_failed"


async def test_stored_file_failing_inspection_is_refused(env: Env) -> None:
    doc_id, version_id = await env.version(b"caf\xe9 not utf-8")  # bypasses upload validation
    job_id = await env.request(doc_id, version_id)
    await env.worker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "file_rejected")


async def test_malicious_docx_is_recorded_as_a_failed_extraction(env: Env) -> None:
    doc_id, version_id = await env.version(docx_with_doctype(), "docx")
    job_id = await env.request(doc_id, version_id)
    await env.worker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code, job.retry_count) == ("failed", "xml_doctype", 0)
    (row,) = await env.extractions(version_id=version_id)
    assert (row.status, row.error_code, row.raw_text_key) == ("failed", "xml_doctype", None)
    assert env.objects() == []
    assert "extraction.failed" in await env.audit(version_id)


# --- Retries -------------------------------------------------------------------------------------


async def test_transient_failures_are_retried_with_backoff_then_fail(env: Env) -> None:
    async def crashing(path: Path, context: ExtractionContext, limits: SandboxLimits) -> dict[str, Any]:
        raise ExtractionFailed("extractor_crashed", "boom", retryable=True)

    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    worker = env.worker(run_sandbox=crashing)
    for attempt in range(1, 4):
        assert await worker.run_once() == job_id
        job = await env.get(IngestionJob, job_id)
        assert (job.status, job.retry_count) == ("queued", attempt)
        assert await worker.claim() is None  # not due yet (backoff)
        await env.sql(
            "UPDATE ingestion_jobs SET next_retry_at = now() - interval '1 second' WHERE id = :id", id=job_id
        )
    await worker.run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code, job.retry_count) == ("failed", "extractor_crashed", 3)
    types = [e.event_type for e in await env.events(job_id)]
    assert types.count("retry_scheduled") == 3
    assert len(await env.extractions(version_id=version_id)) == 4  # every attempt is recorded

    # A manual retry is allowed again and starts a fresh retry budget.
    job = await env.change(job_id, "retry")
    assert (job.status, job.retry_count) == ("queued", 0)


async def test_timeouts_are_not_retried(env: Env) -> None:
    async def slow(path: Path, context: ExtractionContext, limits: SandboxLimits) -> dict[str, Any]:
        raise ExtractionFailed("timeout", "too slow")

    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    await env.worker(run_sandbox=slow).run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "timeout")


# --- Leases --------------------------------------------------------------------------------------


async def test_cancel_during_extraction_discards_the_result(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)

    async def cancel_midway(path: Path, context: ExtractionContext, limits: SandboxLimits) -> dict[str, Any]:
        await env.change(job_id, "cancel")
        return await inprocess(path, context, limits)

    await env.worker(run_sandbox=cancel_midway).run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "cancelled" and job.lease_expires_at is None
    assert await env.extractions() == []
    assert env.objects() == []  # stored outputs were deleted again


async def test_error_after_the_commit_keeps_the_stored_result(env: Env) -> None:
    """Regression: an error that arrives after PostgreSQL committed (a lost COMMIT
    acknowledgement) used to delete the objects of the committed row, leaving a result that
    could never be read. The objects are now deleted only once the row is confirmed absent."""
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)

    def mark(session: Session, *_: Any) -> None:
        if any(isinstance(obj, KnowledgeExtraction) for obj in session.new):
            session.info["extraction_inserted"] = True

    def lose_acknowledgement(session: Session) -> None:
        if session.info.pop("extraction_inserted", False):
            raise ConnectionResetError("connection lost after COMMIT")

    event.listen(Session, "before_flush", mark)
    event.listen(Session, "after_commit", lose_acknowledgement)
    try:
        await env.worker().run_once()
    finally:
        event.remove(Session, "before_flush", mark)
        event.remove(Session, "after_commit", lose_acknowledgement)

    job = await env.get(IngestionJob, job_id)
    (row,) = await env.extractions(version_id=version_id)
    assert job.status == "succeeded" and job.result_summary["extraction_id"] == str(row.id)
    assert len(env.objects()) == 3  # kept: they belong to the committed row
    async with env.db.session_factory() as session:
        _, data = await extraction_service.read_extraction_output(
            session, env.actor, row.id, "normalized", env.storage
        )
    assert hashlib.sha256(data).hexdigest() == row.normalized_text_sha256


async def test_error_before_the_commit_still_deletes_the_stored_objects(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)

    def broken_audit(*_: Any, **__: Any) -> None:
        raise ConnectionResetError("connection lost before COMMIT")

    monkeypatch.setattr("app.modules.extraction.worker.record_knowledge_event", broken_audit)
    await env.worker().run_once()
    assert await env.extractions() == []
    assert env.objects() == []  # the transaction rolled back, so nothing references them
    assert (await env.get(IngestionJob, job_id)).status == "queued"  # retried as transient


async def test_job_actions_check_the_latest_status_not_a_stale_copy(env: Env) -> None:
    """Regression: the API read the job, then locked it without refreshing that copy, so a
    transition was checked against an outdated status."""
    # Another admin cancels a pending job; a 'start' prepared from the older read must not
    # bring it back.
    doc_id, version_id = await env.version()
    pending = await env.request(doc_id, version_id, start=False)
    async with env.db.session_factory() as session:
        # Held like change_job holds it between its unlocked read and the lock (the session's
        # identity map is weak: an unreferenced copy would simply be reloaded).
        held = await extraction_service.get_job(session, env.actor, pending)
        assert held.status == "pending"
        await env.change(pending, "cancel")
        with pytest.raises(ConflictError, match="cannot move from"):
            await extraction_service.change_job(session, env.actor, pending, "start")
    assert (await env.get(IngestionJob, pending)).status == "cancelled"

    # The worker finishes a job while an admin's request still holds it as 'queued': a cancel
    # must not overwrite the succeeded job.
    doc_id, version_id = await env.version()
    queued = await env.request(doc_id, version_id)
    async with env.db.session_factory() as session:
        held = await extraction_service.get_job(session, env.actor, queued)
        assert held.status == "queued"
        assert await env.worker().run_once() == queued
        with pytest.raises(ConflictError, match="cannot move from"):
            await extraction_service.change_job(session, env.actor, queued, "cancel")
    job = await env.get(IngestionJob, queued)
    assert job.status == "succeeded" and len(await env.extractions(version_id=version_id)) == 1


async def test_lost_lease_stops_the_running_extraction(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    cancelled = asyncio.Event()

    async def long_running(path: Path, context: ExtractionContext, limits: SandboxLimits) -> dict[str, Any]:
        await env.sql("UPDATE ingestion_jobs SET worker_id = 'someone-else' WHERE id = :id", id=job_id)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    await asyncio.wait_for(env.worker(run_sandbox=long_running, heartbeat_seconds=0.05).run_once(), 10)
    assert cancelled.is_set()  # the heartbeat noticed and the child would have been killed
    assert await env.extractions() == []


async def test_heartbeats_extend_the_lease_while_extracting(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    leases: list[Any] = []

    async def slowish(path: Path, context: ExtractionContext, limits: SandboxLimits) -> dict[str, Any]:
        for _ in range(3):
            await asyncio.sleep(0.15)
            leases.append(
                await env.scalar("SELECT heartbeat_at FROM ingestion_jobs WHERE id = :id", id=job_id)
            )
        return await inprocess(path, context, limits)

    await env.worker(run_sandbox=slowish, heartbeat_seconds=0.05).run_once()
    assert len(set(leases)) == 3  # every check saw a newer heartbeat
    assert (await env.get(IngestionJob, job_id)).status == "succeeded"


async def test_expired_lease_is_taken_over_after_a_crash(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    assert await env.worker("crashed").claim() == job_id
    assert await env.worker("worker-b").claim() is None  # lease still valid
    await env.sql(
        "UPDATE ingestion_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :id", id=job_id
    )
    survivor = env.worker("worker-b")
    assert await survivor.claim() == job_id
    await survivor.run_job(job_id)
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.worker_id) == ("succeeded", "worker-b")
    warnings = [e.message for e in await env.events(job_id) if e.event_type == "warning"]
    assert warnings == ["lease expired; job taken over"]


async def test_repeatedly_abandoned_jobs_fail(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    await env.worker("w0").claim()
    for n in range(1, 5):
        await env.sql(
            "UPDATE ingestion_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :id",
            id=job_id,
        )
        claimed = await env.worker(f"w{n}").claim()
        assert claimed == (job_id if n <= 3 else None)
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "lease_recovery_limit")


async def test_concurrent_workers_claim_a_job_once(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    claims = await asyncio.gather(*(env.worker(f"w{i}").claim() for i in range(5)))
    assert [c for c in claims if c is not None] == [job_id]


# --- Constraints ---------------------------------------------------------------------------------


async def test_database_constraints_on_jobs_and_extractions(env: Env) -> None:
    doc_id, version_id = await env.version()
    job_id = await env.request(doc_id, version_id)
    with pytest.raises(IntegrityError, match="lease_only_running"):
        await env.sql("UPDATE ingestion_jobs SET lease_expires_at = now() WHERE id = :id", id=job_id)
    base = (
        "INSERT INTO knowledge_extractions (id, job_id, source_id, document_id, version_id, page_id, "
        "input_kind, input_format, input_sha256, input_size, extractor, extractor_version, engine, "
        "normalizer_version, quality_version, status, error_code, raw_text_key) "
        "SELECT gen_random_uuid(), j.id, j.source_id, "
        "j.document_id, j.version_id, NULL, 'document_version', 'txt', repeat('a', 64), 1, 'txt', '1', "
        "'e', '1', '1', :status, :code, :key FROM ingestion_jobs j WHERE j.id = :job"
    )
    with pytest.raises(IntegrityError, match="outputs_match_status"):
        await env.sql(base, status="succeeded", code=None, key=None, job=job_id)  # result without outputs
    with pytest.raises(IntegrityError, match="outputs_match_status"):
        await env.sql(base, status="failed", code="x", key="extractions/a/b.txt", job=job_id)
    with pytest.raises(IntegrityError, match="failure_has_code"):
        await env.sql(base, status="failed", code=None, key=None, job=job_id)
    full = (
        "INSERT INTO knowledge_extractions (id, job_id, source_id, document_id, version_id, input_kind, "
        "input_format, input_sha256, input_size, extractor, extractor_version, engine, normalizer_version, "
        "quality_version, status, storage_provider, raw_text_key, raw_text_sha256, raw_text_bytes, "
        "normalized_text_key, normalized_text_sha256, normalized_text_bytes, metadata_key, metadata_sha256, "
        "metadata_bytes) SELECT gen_random_uuid(), j.id, j.source_id, j.document_id, j.version_id, "
        "'document_version', 'txt', repeat('a', 64), 1, 'txt', '1', 'e', '1', '1', 'succeeded', 'local', "
        ":key, repeat('b', 64), 1, 'extractions/a/n.txt', repeat('b', 64), 1, 'extractions/a/m.json', "
        "repeat('b', 64), 1 FROM ingestion_jobs j WHERE j.id = :job"
    )
    for unsafe in ("../../etc/passwd", "/abs/path.txt", "s3://bucket/key", "a\\b.txt"):
        with pytest.raises(IntegrityError, match="raw_text_key_safe"):
            await env.sql(full, key=unsafe, job=job_id)
    await env.sql(full, key="extractions/a/r.txt", job=job_id)  # the well-formed row is accepted
    neither = base.replace("j.version_id, NULL, 'document_version'", "NULL, NULL, 'website_page'")
    with pytest.raises(IntegrityError, match="one_input"):
        await env.sql(neither, status="failed", code="x", key=None, job=job_id)


# --- Website pages -------------------------------------------------------------------------------

PAGE_HTML = (
    '<html lang="en"><head><title>About</title><link rel="canonical" href="https://example.com/about">'
    "</head><body><nav>Menu</nav><main><h1>About Dr. Example</h1><p>Biography paragraph.</p></main>"
    "</body></html>"
)


async def page_setup(env: Env, *, html: str = PAGE_HTML, path: str = "/about", **headers: str) -> tuple:
    async with env.db.session_factory() as session:
        source = await make_source(session, base_url="https://example.com/", ingestion_method="web_crawl")
        source_id = source.id
        await session.commit()
    async with env.db.session_factory() as session:
        await crawl_service.put_config(
            session, env.actor, source_id, CrawlConfigUpdate(enabled=True, allowed_domains=["example.com"])
        )
    await env.sql("UPDATE knowledge_sources SET status = 'active' WHERE id = :id", id=source_id)
    url = f"https://example.com{path}"
    async with env.db.session_factory() as session:
        page = WebsiteCrawlPage(
            source_id=source_id,
            url=url,
            url_hash=url_hash(url),
            original_url=url,
            discovery_method="seed",
            depth=0,
            crawl_status="fetched",
            content_type="text/html",
        )
        session.add(page)
        await session.commit()
        page_id = page.id
    env.web.add("example.com", "/robots.txt", httpx.Response(200, text="User-agent: *\nDisallow: /private\n"))
    env.web.page("example.com", path, html, **headers)
    return source_id, page_id


async def request_page(env: Env, source_id: uuid.UUID, page_id: uuid.UUID) -> uuid.UUID:
    async with env.db.session_factory() as session:
        return (await extraction_service.request_page_extraction(session, env.actor, source_id, page_id)).id


async def test_page_extraction_end_to_end(env: Env) -> None:
    source_id, page_id = await page_setup(env, etag='"v1"')
    job_id = await request_page(env, source_id, page_id)
    await env.worker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded", job.error_code
    (row,) = await env.extractions(page_id=page_id)
    assert (row.input_kind, row.input_format, row.http_status) == ("website_page", "html", 200)
    assert row.source_url == "https://example.com/about" and row.fetched_at is not None
    assert row.title == "About" and row.language == "en"
    assert row.metadata_["canonical_url"] == "https://example.com/about"
    assert row.metadata_["http"]["etag"] == '"v1"'
    text_out = (env.root / row.normalized_text_key).read_text(encoding="utf-8")
    assert text_out == "# About Dr. Example\n\nBiography paragraph.\n"
    seen = [s for s in env.web.seen if s.path == "/about"]
    assert seen and all(s.url_host == PUBLIC_IP and s.host_header == "example.com" for s in seen)
    assert "extraction.completed" in await env.audit(source_id)


async def test_page_requests_are_scoped_to_their_source(env: Env) -> None:
    _, page_id = await page_setup(env)
    async with env.db.session_factory() as session:
        other = await make_source(session, base_url="https://other.example/", ingestion_method="web_crawl")
        await session.commit()
    with pytest.raises(NotFoundError):
        await request_page(env, other.id, page_id)


async def test_unfetched_pages_and_inactive_sources_are_refused(env: Env) -> None:
    source_id, page_id = await page_setup(env)
    await env.sql("UPDATE website_crawl_pages SET crawl_status = 'blocked_robots' WHERE id = :id", id=page_id)
    with pytest.raises(ConflictError, match="fetched"):
        await request_page(env, source_id, page_id)
    await env.sql("UPDATE website_crawl_pages SET crawl_status = 'fetched' WHERE id = :id", id=page_id)
    await env.sql("UPDATE knowledge_sources SET status = 'paused' WHERE id = :id", id=source_id)
    with pytest.raises(ConflictError, match="active"):
        await request_page(env, source_id, page_id)


async def test_source_paused_after_queueing_stops_the_job(env: Env) -> None:
    source_id, page_id = await page_setup(env)
    job_id = await request_page(env, source_id, page_id)
    await env.sql("UPDATE knowledge_sources SET status = 'paused' WHERE id = :id", id=source_id)
    await env.worker().run_once()
    assert (await env.get(IngestionJob, job_id)).error_code == "source_not_crawlable"
    assert not [s for s in env.web.seen if s.path == "/about"]  # nothing fetched


@pytest.mark.parametrize(
    ("setup", "code", "retried"),
    [
        (
            lambda web: web.add(
                "example.com", "/robots.txt", httpx.Response(200, text="User-agent: *\nDisallow: /")
            ),
            "robots_disallowed",
            False,
        ),
        (
            lambda web: web.add(
                "example.com",
                "/about",
                httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF"),
            ),
            "unsupported_content_type",
            False,
        ),
        (lambda web: web.add("example.com", "/about", httpx.Response(404, text="gone")), "http_404", False),
        (lambda web: web.add("example.com", "/about", httpx.Response(503, text="busy")), "http_503", True),
        (
            lambda web: web.add(
                "example.com", "/about", httpx.Response(302, headers={"location": "https://evil.example/x"})
            ),
            "fetch_domain_not_allowed",
            False,
        ),
    ],
)
async def test_page_fetch_rules(env: Env, setup, code: str, retried: bool) -> None:
    source_id, page_id = await page_setup(env)
    setup(env.web)
    job_id = await request_page(env, source_id, page_id)
    await env.worker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == ("queued" if retried else "failed")
    assert job.error_code == code
    assert await env.extractions() == []


async def test_dns_rebinding_to_a_private_address_is_refused(env: Env) -> None:
    source_id, page_id = await page_setup(env)
    job_id = await request_page(env, source_id, page_id)
    env.dns.answers["example.com"] = ["10.0.0.5"]  # changes after the job was created
    await env.worker().run_once()
    job = await env.get(IngestionJob, job_id)
    # The first request (robots.txt) is refused at address validation; robots fails closed.
    assert (job.status, job.error_code) == ("failed", "robots_disallowed")
    assert not env.web.seen  # no request ever left


async def test_out_of_scope_canonical_is_dropped_with_a_warning(env: Env) -> None:
    html = PAGE_HTML.replace("https://example.com/about", "https://evil.example/about")
    source_id, page_id = await page_setup(env, html=html)
    await request_page(env, source_id, page_id)
    await env.worker().run_once()
    (row,) = await env.extractions(page_id=page_id)
    assert "canonical_url" not in row.metadata_
    assert "canonical_out_of_scope" in [w["code"] for w in row.quality["warnings"]]


@pytest.mark.parametrize(("lang", "warned"), [("fr", True), ("de-DE", True), ("en-GB", False), ("", False)])
async def test_non_english_language_declarations_are_warned_not_rejected(
    env: Env, lang: str, warned: bool
) -> None:
    html = PAGE_HTML.replace('<html lang="en">', f'<html lang="{lang}">' if lang else "<html>")
    source_id, page_id = await page_setup(env, html=html)
    job_id = await request_page(env, source_id, page_id)
    await env.worker().run_once()
    assert (await env.get(IngestionJob, job_id)).status == "succeeded"  # a warning, never a failure
    (row,) = await env.extractions(page_id=page_id)
    codes = [w["code"] for w in row.quality["warnings"]]
    assert ("language_not_english" in codes) is warned
    assert codes.count("language_not_english") <= 1


async def test_page_jobs_freeze_the_crawl_configuration(env: Env) -> None:
    source_id, page_id = await page_setup(env)
    job_id = await request_page(env, source_id, page_id)
    job = await env.get(IngestionJob, job_id)
    assert job.parameters["config"]["allowed_domains"] == ["example.com"]
    assert job.parameters["url"] == "https://example.com/about"
    count = await env.scalar("SELECT count(*) FROM ingestion_jobs WHERE page_id = :id", id=page_id)
    assert count == 1
    async with env.db.session_factory() as session:
        total = await session.scalar(select(func.count()).select_from(IngestionJob))
    assert total == 1
