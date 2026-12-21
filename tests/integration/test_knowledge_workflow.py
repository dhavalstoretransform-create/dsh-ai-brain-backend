"""KMS services on real PostgreSQL: approval workflow, agent access enforcement, ingestion jobs."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, InvalidInputError, PermissionDeniedError
from app.modules.ingestion import service as ingestion
from app.modules.ingestion.models import JobStatus, JobType
from app.modules.knowledge import service
from app.modules.knowledge.access import authorize_chunk_ids, resolve_document_access, retrievable_chunks
from app.modules.knowledge.constants import AccessLevel, ApprovalStatus, VersionStatus
from app.modules.knowledge.models import (
    KnowledgeAuditLog,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
)
from tests.integration.kms_fixtures import (
    MANAGER,
    READER,
    active_version,
    add_chunks,
    approved_version,
    make_actor,
    make_agent,
    make_document,
    make_source,
    sha,
)

pytestmark = [pytest.mark.postgres, pytest.mark.anyio]


# --- Approval workflow --------------------------------------------------------------------------


async def test_new_version_is_pending_and_registered(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    assert document.status == "discovered"
    version = await service.register_version(kms_session, actor, document.id, content_hash=sha("a"))
    assert (version.version_number, version.status, version.approval_status) == (1, "registered", "pending")
    assert document.status == "registered"
    second = await service.register_version(kms_session, actor, document.id, content_hash=sha("b"))
    assert second.version_number == 2
    with pytest.raises(ConflictError):  # same content twice
        await service.register_version(kms_session, actor, document.id, content_hash=sha("a"))


async def test_approve_records_history_and_approver(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await approved_version(kms_session, actor, document.id)
    assert (version.status, version.approval_status, version.approved_by_id) == (
        "approved",
        "approved",
        actor.id,
    )
    history = await service.approval_history(kms_session, version.id)
    assert [h.status for h in history] == ["pending", "approved"]


async def test_reject_requires_reason_and_is_final(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await service.register_version(kms_session, actor, document.id, content_hash=sha("r"))
    await service.submit_for_approval(kms_session, actor, version.id)
    with pytest.raises(InvalidInputError):
        await service.decide_approval(kms_session, actor, version.id, ApprovalStatus.REJECTED)
    await service.decide_approval(
        kms_session, actor, version.id, ApprovalStatus.REJECTED, comment="Off-brand"
    )
    assert (version.status, version.approval_status) == ("rejected", "rejected")
    with pytest.raises(ConflictError):  # cannot be resubmitted or ingested
        await service.submit_for_approval(kms_session, actor, version.id)
    with pytest.raises(ConflictError):
        await service.set_pipeline_status(kms_session, None, version.id, VersionStatus.INGESTION_PENDING)
    history = await service.approval_history(kms_session, version.id)
    assert [(h.status, h.comment) for h in history] == [("pending", ""), ("rejected", "Off-brand")]


async def test_changes_requested_then_resubmitted_keeps_full_history(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await service.register_version(kms_session, actor, document.id, content_hash=sha("c"))
    await service.submit_for_approval(kms_session, actor, version.id)
    await service.decide_approval(
        kms_session, actor, version.id, ApprovalStatus.CHANGES_REQUESTED, comment="Fix the title"
    )
    assert (version.status, version.approval_status) == ("registered", "changes_requested")
    await service.submit_for_approval(kms_session, actor, version.id, comment="Title fixed")
    await service.decide_approval(kms_session, actor, version.id, ApprovalStatus.APPROVED)
    history = await service.approval_history(kms_session, version.id)
    assert [h.status for h in history] == ["pending", "changes_requested", "pending", "approved"]


async def test_approval_needs_the_approve_permission(kms_session: AsyncSession) -> None:
    manager = await make_actor(kms_session, MANAGER)  # knowledge.manage, not knowledge.approve
    reader = await make_actor(kms_session, READER)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    with pytest.raises(PermissionDeniedError):
        await service.register_version(kms_session, reader, document.id, content_hash=sha("x"))
    version = await service.register_version(kms_session, manager, document.id, content_hash=sha("x"))
    await service.submit_for_approval(kms_session, manager, version.id)
    with pytest.raises(PermissionDeniedError):
        await service.decide_approval(kms_session, manager, version.id, ApprovalStatus.APPROVED)
    assert version.approval_status == "pending"


async def test_unapproved_or_unindexed_versions_cannot_be_activated(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    manager = await make_actor(kms_session, MANAGER)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    pending = await service.register_version(kms_session, actor, document.id, content_hash=sha("p"))
    with pytest.raises(ConflictError):
        await service.activate_version(kms_session, actor, pending.id)
    approved = await approved_version(kms_session, actor, document.id, "approved")
    with pytest.raises(ConflictError):  # approved but not indexed yet
        await service.activate_version(kms_session, actor, approved.id)
    for status in (VersionStatus.INGESTION_PENDING, VersionStatus.PROCESSING, VersionStatus.INDEXED):
        await service.set_pipeline_status(kms_session, None, approved.id, status)
    with pytest.raises(PermissionDeniedError):  # activation needs knowledge.approve
        await service.activate_version(kms_session, manager, approved.id)
    await service.activate_version(kms_session, actor, approved.id)
    assert document.status == "active" and document.current_version_id == approved.id


async def test_activating_a_new_version_supersedes_the_old_one(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    v1, _ = await active_version(kms_session, actor, document.id, "one")
    v2, _ = await active_version(kms_session, actor, document.id, "two")
    await kms_session.refresh(v1)
    assert (v1.status, v2.status) == ("superseded", "active")
    assert v1.superseded_at is not None
    assert document.current_version_id == v2.id


async def test_workflow_is_audited_without_content(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version, _ = await active_version(kms_session, actor, document.id)
    actions = (
        await kms_session.execute(
            select(KnowledgeAuditLog.action, KnowledgeAuditLog.actor_id)
            .where(KnowledgeAuditLog.entity_id.in_([version.id, document.id]))
            .order_by(KnowledgeAuditLog.created_at)
        )
    ).all()
    assert [a for a, _ in actions] == [
        "version.registered",
        "version.pending_approval",
        "version.approved",
        "version.ingestion_pending",
        "version.processing",
        "version.indexed",
        "version.active",
        "document.activated",
    ]
    assert {actor_id for a, actor_id in actions if a in {"version.approved", "version.active"}} == {actor.id}
    values = (await kms_session.execute(select(KnowledgeAuditLog.new_values))).scalars().all()
    assert not any("content" in (v or {}) for v in values)


async def test_unsafe_storage_reference_is_refused_before_the_database(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    bad = service.StoredFile("local", "../secrets.env", "application/pdf", 10)
    with pytest.raises(InvalidInputError):
        await service.register_version(
            kms_session, actor, document.id, content_hash=sha("f"), stored_file=bad
        )
    exe = service.StoredFile("local", "uploads/tool.exe", "application/x-msdownload", 10)
    with pytest.raises(InvalidInputError):
        await service.register_version(
            kms_session, actor, document.id, content_hash=sha("g"), stored_file=exe
        )


# --- Agent access enforcement -------------------------------------------------------------------


async def _setup(session: AsyncSession, *, sensitivity: str = "public", source_status: str = "active"):
    actor = await make_actor(session)
    source = await make_source(session, status=source_status)
    document = await make_document(session, source.id, sensitivity_level=sensitivity)
    version, chunks = await active_version(session, actor, document.id)
    agent = await make_agent(session)
    return actor, source, document, version, chunks, agent


async def _allowed_ids(
    session: AsyncSession, agent_id: uuid.UUID, chunks: list[KnowledgeChunk]
) -> set[uuid.UUID]:
    return {c.id for c in await authorize_chunk_ids(session, agent_id, [c.id for c in chunks])}


async def test_default_deny_without_rules(kms_session: AsyncSession) -> None:
    _, _, document, _, chunks, agent = await _setup(kms_session)
    decision = await resolve_document_access(kms_session, agent.id, document.id)
    assert (decision.level, decision.reason) == (AccessLevel.DENY, "no_rule")
    assert await _allowed_ids(kms_session, agent.id, chunks) == set()


async def test_source_rule_grants_retrieval(kms_session: AsyncSession) -> None:
    actor, source, document, _, chunks, agent = await _setup(kms_session)
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.RETRIEVE, source_id=source.id)
    decision = await resolve_document_access(kms_session, agent.id, document.id)
    assert decision.level is AccessLevel.RETRIEVE and decision.allows_content
    assert await _allowed_ids(kms_session, agent.id, chunks) == {c.id for c in chunks}


async def test_document_rule_overrides_source_rule(kms_session: AsyncSession) -> None:
    actor, source, document, _, chunks, agent = await _setup(kms_session)
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.FULL, source_id=source.id)
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.DENY, document_id=document.id)
    assert (await resolve_document_access(kms_session, agent.id, document.id)).reason == "document_rule_deny"
    assert await _allowed_ids(kms_session, agent.id, chunks) == set()
    # And the other way round: a document grant inside a denied source.
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.DENY, source_id=source.id)
    await service.set_agent_access(
        kms_session, actor, agent.id, AccessLevel.RETRIEVE, document_id=document.id
    )
    assert await _allowed_ids(kms_session, agent.id, chunks) == {c.id for c in chunks}


async def test_metadata_level_never_returns_content(kms_session: AsyncSession) -> None:
    actor, source, document, _, chunks, agent = await _setup(kms_session)
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.METADATA, source_id=source.id)
    decision = await resolve_document_access(kms_session, agent.id, document.id)
    assert decision.allows_metadata and not decision.allows_content
    assert await _allowed_ids(kms_session, agent.id, chunks) == set()


async def test_inactive_agent_and_expired_rule_are_denied(kms_session: AsyncSession) -> None:
    actor, source, document, _, chunks, agent = await _setup(kms_session)
    past = datetime.now(UTC) - timedelta(minutes=1)
    await service.set_agent_access(
        kms_session, actor, agent.id, AccessLevel.RETRIEVE, source_id=source.id, expires_at=past
    )
    assert (await resolve_document_access(kms_session, agent.id, document.id)).reason == "no_rule"
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.RETRIEVE, source_id=source.id)
    await service.set_agent_active(kms_session, actor, agent.id, False)
    assert (await resolve_document_access(kms_session, agent.id, document.id)).reason == "agent_inactive"
    assert await _allowed_ids(kms_session, agent.id, chunks) == set()


async def test_sensitivity_ceiling_and_restricted_content(kms_session: AsyncSession) -> None:
    actor, source, document, _, chunks, agent = await _setup(kms_session, sensitivity="restricted")
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.FULL, source_id=source.id)
    # Agent ceiling is "internal": restricted is above it.
    assert (
        await resolve_document_access(kms_session, agent.id, document.id)
    ).reason == "above_sensitivity_ceiling"
    agent.max_sensitivity_level = "restricted"
    await kms_session.flush()
    # Ceiling allows it, but a source rule never unlocks restricted content.
    decision = await resolve_document_access(kms_session, agent.id, document.id)
    assert decision.reason == "restricted_needs_document_rule"
    assert await _allowed_ids(kms_session, agent.id, chunks) == set()
    await service.set_agent_access(
        kms_session, actor, agent.id, AccessLevel.RETRIEVE, document_id=document.id
    )
    assert await _allowed_ids(kms_session, agent.id, chunks) == {c.id for c in chunks}


async def test_unapproved_archived_inactive_and_superseded_content_is_never_retrieved(
    kms_session: AsyncSession,
) -> None:
    actor, source, document, _v1, old_chunks, agent = await _setup(kms_session)
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.FULL, source_id=source.id)
    assert await _allowed_ids(kms_session, agent.id, old_chunks) == {c.id for c in old_chunks}

    # A newer version that is only approved (not active) is invisible.
    pending = await approved_version(kms_session, actor, document.id, "draft")
    for status in (VersionStatus.INGESTION_PENDING, VersionStatus.PROCESSING):
        await service.set_pipeline_status(kms_session, None, pending.id, status)
    draft_chunks = await add_chunks(kms_session, pending)
    assert await _allowed_ids(kms_session, agent.id, draft_chunks) == set()

    # After activation the old version is superseded: its chunks disappear, the new ones appear.
    await service.set_pipeline_status(kms_session, None, pending.id, VersionStatus.INDEXED)
    await service.activate_version(kms_session, actor, pending.id)
    assert await _allowed_ids(kms_session, agent.id, old_chunks) == set()
    assert await _allowed_ids(kms_session, agent.id, draft_chunks) == {c.id for c in draft_chunks}

    # Pausing the source hides everything; so does archiving the document.
    source.status = "paused"
    await kms_session.flush()
    assert await _allowed_ids(kms_session, agent.id, draft_chunks) == set()
    source.status = "active"
    await service.archive_document(kms_session, actor, document.id)
    assert await _allowed_ids(kms_session, agent.id, draft_chunks) == set()
    assert (await resolve_document_access(kms_session, agent.id, document.id)).reason == "document_not_active"


async def test_pending_review_source_is_not_retrievable(kms_session: AsyncSession) -> None:
    actor, source, document, _, chunks, agent = await _setup(kms_session, source_status="pending_review")
    await service.set_agent_access(kms_session, actor, agent.id, AccessLevel.FULL, source_id=source.id)
    assert (await resolve_document_access(kms_session, agent.id, document.id)).reason == "source_not_active"
    assert await _allowed_ids(kms_session, agent.id, chunks) == set()


async def test_access_rules_need_agents_manage(kms_session: AsyncSession) -> None:
    _, source, _, _, _, agent = await _setup(kms_session)
    reader = await make_actor(kms_session, READER)
    with pytest.raises(PermissionDeniedError):
        await service.set_agent_access(kms_session, reader, agent.id, AccessLevel.FULL, source_id=source.id)


async def test_sql_and_python_resolution_agree(kms_session: AsyncSession) -> None:
    actor, _source, document, _, _chunks, agent = await _setup(kms_session)
    for level in AccessLevel:
        await service.set_agent_access(kms_session, actor, agent.id, level, document_id=document.id)
        decision = await resolve_document_access(kms_session, agent.id, document.id)
        rows = (await kms_session.execute(retrievable_chunks(agent.id))).scalars().all()
        assert bool(rows) == decision.allows_content, level


# --- Ingestion jobs -----------------------------------------------------------------------------


async def test_job_lifecycle_records_events(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await approved_version(kms_session, actor, document.id)
    job = await ingestion.create_job(kms_session, actor, JobType.CHUNKING, version_id=version.id)
    assert (job.status, job.document_id, job.requested_by_id) == ("queued", document.id, actor.id)
    await ingestion.start_job(kms_session, None, job.id, worker_id="worker-1")
    await ingestion.report_progress(kms_session, None, job.id, 50, "halfway")
    await ingestion.complete_job(kms_session, None, job.id, result_summary={"chunks": 12, "text": "secret"})
    assert (job.status, job.progress_percent) == ("succeeded", 100)
    assert job.result_summary == {"chunks": 12}  # content keys are redacted
    events = await ingestion.job_events(kms_session, job.id)
    assert [(e.event_type, e.to_status) for e in events] == [
        ("created", "queued"),
        ("status_changed", "running"),
        ("progress", None),
        ("status_changed", "succeeded"),
    ]


async def test_job_failure_and_retries(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    source = await make_source(kms_session)
    job = await ingestion.create_job(
        kms_session, actor, JobType.SOURCE_DISCOVERY, source_id=source.id, max_retries=1
    )
    await ingestion.start_job(kms_session, None, job.id)
    with pytest.raises(InvalidInputError):
        await ingestion.fail_job(kms_session, None, job.id, error_code="")
    await ingestion.fail_job(kms_session, None, job.id, error_code="timeout", error_message="Fetch timed out")
    assert (job.status, job.error_code) == ("failed", "timeout")
    await ingestion.retry_job(kms_session, None, job.id, delay=timedelta(minutes=5))
    assert (job.status, job.retry_count) == ("queued", 1) and job.next_retry_at is not None
    await ingestion.start_job(kms_session, None, job.id)
    await ingestion.fail_job(kms_session, None, job.id, error_code="timeout")
    with pytest.raises(ConflictError):  # max_retries reached
        await ingestion.retry_job(kms_session, None, job.id)
    events = [e.event_type for e in await ingestion.job_events(kms_session, job.id)]
    assert events.count("error") == 2 and events.count("retry_scheduled") == 1


async def test_invalid_job_transitions_and_permissions(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    reader = await make_actor(kms_session, READER)
    source = await make_source(kms_session)
    with pytest.raises(PermissionDeniedError):
        await ingestion.create_job(kms_session, reader, JobType.SOURCE_DISCOVERY, source_id=source.id)
    job = await ingestion.create_job(kms_session, actor, JobType.SOURCE_DISCOVERY, source_id=source.id)
    with pytest.raises(ConflictError):  # queued -> succeeded skips running
        await ingestion.complete_job(kms_session, None, job.id)
    with pytest.raises(ConflictError):
        await ingestion.report_progress(kms_session, None, job.id, 10)
    with pytest.raises(PermissionDeniedError):
        await ingestion.start_job(kms_session, reader, job.id)
    await ingestion.cancel_job(kms_session, actor, job.id)
    assert job.status == JobStatus.CANCELLED
    with pytest.raises(ConflictError):
        await ingestion.retry_job(kms_session, None, job.id)


async def test_unapproved_version_cannot_be_queued_for_ingestion(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await service.register_version(kms_session, actor, document.id, content_hash=sha("n"))
    with pytest.raises(ConflictError):
        await ingestion.create_job(kms_session, actor, JobType.CHUNKING, version_id=version.id)


async def test_failed_pipeline_version_can_be_retried(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await approved_version(kms_session, actor, document.id)
    await service.set_pipeline_status(kms_session, None, version.id, VersionStatus.INGESTION_PENDING)
    with pytest.raises(InvalidInputError):
        await service.set_pipeline_status(kms_session, None, version.id, VersionStatus.FAILED)
    await service.set_pipeline_status(
        kms_session, None, version.id, VersionStatus.FAILED, failure_reason="extractor crashed"
    )
    await service.set_pipeline_status(kms_session, None, version.id, VersionStatus.INGESTION_PENDING)
    stored = await kms_session.get(KnowledgeDocumentVersion, version.id)
    assert stored.status == "ingestion_pending"
    assert (await kms_session.get(KnowledgeDocument, document.id)).status == "registered"
