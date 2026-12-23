"""KMS schema: tables, foreign keys, unique constraints, CHECKs and triggers (real PostgreSQL)."""

import uuid
from typing import Any

import pytest
from sqlalchemy import delete, inspect, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.chunking.models import KnowledgeChunkingRun
from app.modules.ingestion.models import IngestionJob, IngestionJobEvent
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeAgentAccess,
    KnowledgeApproval,
    KnowledgeAuditLog,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentTaxonomy,
    KnowledgeDocumentVersion,
    KnowledgeSource,
    KnowledgeSourceReference,
    KnowledgeTaxonomy,
)
from tests.integration.kms_fixtures import (
    active_version,
    add_chunks,
    approved_version,
    make_actor,
    make_agent,
    make_chunking_run,
    make_document,
    make_source,
    sha,
)

pytestmark = [pytest.mark.postgres, pytest.mark.anyio]

KMS_TABLE_NAMES = {
    "knowledge_sources",
    "knowledge_documents",
    "knowledge_document_versions",
    "knowledge_chunks",
    "knowledge_approvals",
    "knowledge_agents",
    "knowledge_agent_access",
    "ingestion_jobs",
    "ingestion_job_events",
    "knowledge_source_references",
    "knowledge_audit_logs",
    "knowledge_taxonomies",
    "knowledge_document_taxonomies",
}


async def _rejects(session: AsyncSession, *objects: Any, statement: Any = None) -> None:
    """The flush/statement must be refused by the database; the outer transaction stays usable."""
    with pytest.raises((IntegrityError, DBAPIError)):
        async with session.begin_nested():
            session.add_all(objects)
            if statement is not None:
                await session.execute(statement)
            await session.flush()


async def test_all_kms_tables_exist(kms_session: AsyncSession) -> None:
    tables = await kms_session.run_sync(lambda s: set(inspect(s.connection()).get_table_names()))
    assert KMS_TABLE_NAMES <= tables
    assert {"users", "roles", "permissions", "audit_logs"} <= tables  # Stage 2 untouched


async def test_document_requires_existing_source(kms_session: AsyncSession) -> None:
    await _rejects(kms_session, KnowledgeDocument(source_id=uuid.uuid4(), title="x", document_type="pdf"))


async def test_source_slug_and_base_url_are_unique(kms_session: AsyncSession) -> None:
    source = await make_source(kms_session, base_url="https://example.com/a")
    base = {"name": "n", "source_type": "website", "trust_level": "official", "ingestion_method": "web_crawl"}
    await _rejects(kms_session, KnowledgeSource(slug=source.slug, **base))
    await _rejects(kms_session, KnowledgeSource(slug="other-slug", base_url="https://example.com/a", **base))


async def test_controlled_values_are_enforced(kms_session: AsyncSession) -> None:
    source = await make_source(kms_session)
    await _rejects(kms_session, statement=update(KnowledgeSource).values(status="published"))
    await _rejects(
        kms_session, KnowledgeDocument(source_id=source.id, title="x", document_type="pdf", status="live")
    )
    await _rejects(
        kms_session,
        KnowledgeDocument(source_id=source.id, title="x", document_type="pdf", sensitivity_level="secret"),
    )


async def test_version_number_and_content_hash_are_unique_per_document(kms_session: AsyncSession) -> None:
    source = await make_source(kms_session)
    document = await make_document(kms_session, source.id)
    kms_session.add(
        KnowledgeDocumentVersion(document_id=document.id, version_number=1, content_hash=sha("a"))
    )
    await kms_session.flush()
    await _rejects(
        kms_session,
        KnowledgeDocumentVersion(document_id=document.id, version_number=1, content_hash=sha("b")),
    )
    await _rejects(
        kms_session,
        KnowledgeDocumentVersion(document_id=document.id, version_number=2, content_hash=sha("a")),
    )
    # The same content may exist in another document.
    other = await make_document(kms_session, source.id)
    kms_session.add(KnowledgeDocumentVersion(document_id=other.id, version_number=1, content_hash=sha("a")))
    await kms_session.flush()


async def test_version_content_is_immutable_and_versions_cannot_be_deleted(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await approved_version(kms_session, actor, document.id)
    table = KnowledgeDocumentVersion
    await _rejects(
        kms_session, statement=update(table).where(table.id == version.id).values(content_hash=sha("z"))
    )
    await _rejects(
        kms_session, statement=update(table).where(table.id == version.id).values(storage_key="a/b")
    )
    await _rejects(kms_session, statement=delete(table).where(table.id == version.id))
    # Workflow columns can change.
    await kms_session.execute(update(table).where(table.id == version.id).values(metadata_={"note": "ok"}))


async def test_ingestion_and_active_statuses_require_approval(kms_session: AsyncSession) -> None:
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    for status in ("approved", "ingestion_pending", "processing", "indexed", "active", "superseded"):
        await _rejects(
            kms_session,
            KnowledgeDocumentVersion(
                document_id=document.id, version_number=1, content_hash=sha(status), status=status
            ),
        )


async def test_only_one_active_version_per_document(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    v1, _ = await active_version(kms_session, actor, document.id, "one")
    v2 = await approved_version(kms_session, actor, document.id, "two")
    table = KnowledgeDocumentVersion
    await _rejects(
        kms_session,
        statement=update(table).where(table.id == v2.id).values(status="active", activated_at=text("now()")),
    )
    assert (await kms_session.get(table, v1.id)).status == "active"


async def test_current_version_must_belong_to_the_document(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    source = await make_source(kms_session)
    first = await make_document(kms_session, source.id)
    second = await make_document(kms_session, source.id)
    version = await approved_version(kms_session, actor, first.id)
    await _rejects(
        kms_session,
        statement=update(KnowledgeDocument)
        .where(KnowledgeDocument.id == second.id)
        .values(current_version_id=version.id),
    )


async def test_active_document_needs_a_current_version(kms_session: AsyncSession) -> None:
    source = await make_source(kms_session)
    await _rejects(
        kms_session, KnowledgeDocument(source_id=source.id, title="x", document_type="pdf", status="active")
    )


async def test_storage_reference_is_validated(kms_session: AsyncSession) -> None:
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    for key in ("/etc/passwd", "a/../b", "s3://bucket/key", "..", "a\\b"):
        await _rejects(
            kms_session,
            KnowledgeDocumentVersion(
                document_id=document.id,
                version_number=1,
                content_hash=sha(key),
                storage_provider="local",
                storage_key=key,
            ),
        )
    await _rejects(  # provider without key
        kms_session,
        KnowledgeDocumentVersion(
            document_id=document.id, version_number=1, content_hash=sha("p"), storage_provider="local"
        ),
    )
    kms_session.add(
        KnowledgeDocumentVersion(
            document_id=document.id,
            version_number=1,
            content_hash=sha("ok"),
            storage_provider="local",
            storage_key="knowledge/2026/guide.pdf",
            mime_type="application/pdf",
            file_size_bytes=1024,
        )
    )
    await kms_session.flush()


async def test_chunks_unique_per_run_and_need_an_approved_version(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    kms_session.add(
        KnowledgeDocumentVersion(document_id=document.id, version_number=1, content_hash=sha("u"))
    )
    await kms_session.flush()
    unapproved = (
        await kms_session.execute(
            select(KnowledgeDocumentVersion).where(KnowledgeDocumentVersion.document_id == document.id)
        )
    ).scalar_one()
    unapproved_run = await make_chunking_run(kms_session, unapproved)

    def chunk(
        version: KnowledgeDocumentVersion, run: KnowledgeChunkingRun, index: int, **extra: Any
    ) -> KnowledgeChunk:
        values: dict[str, Any] = {
            "document_id": version.document_id,
            "version_id": version.id,
            "chunking_run_id": run.id,
            "chunk_index": index,
            "chunk_type": "text",
            "content": "text",
            "content_hash": sha(f"{version.id}{index}{extra}"),
        }
        return KnowledgeChunk(**(values | extra))

    await _rejects(kms_session, chunk(unapproved, unapproved_run, 0))  # trigger: version not approved

    version = await approved_version(kms_session, actor, document.id, "approved")
    run = await make_chunking_run(kms_session, version)
    first = chunk(version, run, 0, qdrant_point_id=uuid.uuid4())
    kms_session.add(first)
    await kms_session.flush()
    await _rejects(kms_session, chunk(version, run, 0))  # duplicate (chunking_run_id, chunk_index)
    await _rejects(kms_session, chunk(version, run, 1, qdrant_point_id=first.qdrant_point_id))  # dup point
    await _rejects(kms_session, chunk(version, run, 2, indexing_status="indexed"))  # indexed, no point
    await _rejects(kms_session, chunk(version, run, 3, token_count=-1))
    # Stage 3.6 structure checks.
    await _rejects(kms_session, chunk(version, run, 4, chunk_type="paragraph"))
    await _rejects(kms_session, chunk(version, run, 5, page_start=3, page_end=2))
    await _rejects(kms_session, chunk(version, run, 6, page_start=0, page_end=1))
    self_id = uuid.uuid4()
    await _rejects(kms_session, chunk(version, run, 7, id=self_id, parent_chunk_id=self_id))
    await _rejects(kms_session, chunk(version, run, 8, chunk_type="section", parent_chunk_id=first.id))
    # The parent must be a chunk of the same run.
    other_run = await make_chunking_run(
        kms_session, version, status="superseded", superseded_at=text("now()")
    )
    await _rejects(kms_session, chunk(version, other_run, 0, parent_chunk_id=first.id))
    # The run must belong to the chunk's version.
    await _rejects(kms_session, chunk(version, unapproved_run, 10))
    # The same index in a different run of the same version is allowed (history is kept per run).
    kms_session.add(chunk(version, other_run, 0))
    await kms_session.flush()
    # A chunk's (version, document) pair must match the version's document.
    other = await make_document(kms_session, (await make_source(kms_session)).id)
    await _rejects(kms_session, chunk(version, run, 9, document_id=other.id))


async def test_chunk_content_is_immutable_and_active_chunks_cannot_be_deleted(
    kms_session: AsyncSession,
) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    _, chunks = await active_version(kms_session, actor, document.id)
    table = KnowledgeChunk
    await _rejects(
        kms_session, statement=update(table).where(table.id == chunks[0].id).values(content="changed")
    )
    await _rejects(kms_session, statement=delete(table).where(table.id == chunks[0].id))
    await kms_session.execute(  # indexing state may change (e.g. removed from Qdrant)
        update(table).where(table.id == chunks[0].id).values(indexing_status="deleted")
    )


async def test_partial_chunks_of_a_failed_run_can_be_removed(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await approved_version(kms_session, actor, document.id)
    chunks = await add_chunks(kms_session, version, 2, indexed=False)
    await kms_session.execute(delete(KnowledgeChunk).where(KnowledgeChunk.id == chunks[0].id))


async def test_agent_access_rules(kms_session: AsyncSession) -> None:
    source = await make_source(kms_session)
    document = await make_document(kms_session, source.id)
    agent = await make_agent(kms_session)
    await _rejects(kms_session, KnowledgeAgentAccess(agent_id=agent.id, access_level="retrieve"))  # no target
    await _rejects(
        kms_session,
        KnowledgeAgentAccess(
            agent_id=agent.id, source_id=source.id, document_id=document.id, access_level="full"
        ),
    )
    await _rejects(
        kms_session, KnowledgeAgentAccess(agent_id=agent.id, source_id=source.id, access_level="all")
    )
    allow = KnowledgeAgentAccess(agent_id=agent.id, source_id=source.id, access_level="retrieve")
    deny = KnowledgeAgentAccess(agent_id=agent.id, document_id=document.id, access_level="deny")
    kms_session.add_all([allow, deny])
    await kms_session.flush()
    await kms_session.refresh(allow)
    await kms_session.refresh(deny)
    assert allow.is_allowed is True and deny.is_allowed is False  # generated column
    await _rejects(
        kms_session, KnowledgeAgentAccess(agent_id=agent.id, source_id=source.id, access_level="full")
    )
    await _rejects(
        kms_session, KnowledgeAgentAccess(agent_id=agent.id, document_id=document.id, access_level="full")
    )
    await _rejects(  # is_allowed cannot be written directly
        kms_session,
        statement=update(KnowledgeAgentAccess)
        .where(KnowledgeAgentAccess.id == deny.id)
        .values(is_allowed=True),
    )


async def test_agent_codes_are_unique_and_formatted(kms_session: AsyncSession) -> None:
    agent = await make_agent(kms_session)
    await _rejects(kms_session, KnowledgeAgent(agent_code=agent.agent_code, name="dup"))
    await _rejects(kms_session, KnowledgeAgent(agent_code="lowercase", name="bad"))


async def test_source_references_deduplicate_episode_urls(kms_session: AsyncSession) -> None:
    show = await make_source(kms_session, source_type="podcast_show")
    platform = await make_source(kms_session, source_type="podcast_platform", canonical_source_id=show.id)
    episode = await make_document(kms_session, show.id, document_type="podcast_episode", external_id="s2e52")
    url = "https://podbay.fm/p/the-love-doc-podcast/e/52"

    def ref(**values: Any) -> KnowledgeSourceReference:
        base = {"source_id": platform.id, "platform": "podbay", "reference_type": "episode"}
        return KnowledgeSourceReference(**(base | values))

    kms_session.add(ref(document_id=episode.id, reference_url=url, external_id="52", is_canonical=True))
    await kms_session.flush()
    await _rejects(kms_session, ref(document_id=episode.id, reference_url=url))  # same URL
    await _rejects(kms_session, ref(reference_url=url + "?x=1", external_id="52"))  # same platform id
    await _rejects(kms_session, ref(document_id=episode.id, reference_url=url + "/2", is_canonical=True))
    await _rejects(
        kms_session, ref(reference_url=url + "/3", is_canonical=True)
    )  # canonical needs a document
    # One episode, many platforms: a second platform reference to the same document is fine.
    kms_session.add(
        ref(document_id=episode.id, reference_url="https://castbox.fm/episode/52", platform="castbox")
    )
    await kms_session.flush()
    # The same episode cannot be registered twice for the show.
    await _rejects(
        kms_session,
        KnowledgeDocument(source_id=show.id, title="dup", document_type="pdf", external_id="s2e52"),
    )


async def test_taxonomy_hierarchy_and_document_links(kms_session: AsyncSession) -> None:
    parent = KnowledgeTaxonomy(taxonomy_type="topic", slug="attachment", name="Attachment")
    kms_session.add(parent)
    await kms_session.flush()
    child = KnowledgeTaxonomy(taxonomy_type="topic", slug="avoidant", name="Avoidant", parent_id=parent.id)
    kms_session.add(child)
    await kms_session.flush()
    await _rejects(kms_session, KnowledgeTaxonomy(taxonomy_type="topic", slug="attachment", name="dup"))
    await _rejects(  # parent of another taxonomy type
        kms_session, KnowledgeTaxonomy(taxonomy_type="tag", slug="x", name="X", parent_id=parent.id)
    )
    # Same slug under a different type is allowed.
    kms_session.add(KnowledgeTaxonomy(taxonomy_type="tag", slug="attachment", name="Attachment tag"))
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    kms_session.add(KnowledgeDocumentTaxonomy(document_id=document.id, taxonomy_id=child.id))
    await kms_session.flush()
    await _rejects(kms_session, KnowledgeDocumentTaxonomy(document_id=document.id, taxonomy_id=child.id))
    await _rejects(
        kms_session, KnowledgeDocumentTaxonomy(document_id=document.id, taxonomy_id=parent.id, confidence=1.5)
    )


async def test_history_tables_are_append_only(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    await approved_version(kms_session, actor, document.id)
    job = IngestionJob(job_type="chunking", document_id=document.id)
    kms_session.add(job)
    await kms_session.flush()
    kms_session.add(IngestionJobEvent(job_id=job.id, event_type="created"))
    await kms_session.flush()

    for table, values in (
        (KnowledgeApproval, {"comment": "rewritten"}),
        (KnowledgeAuditLog, {"action": "version.erased"}),
        (IngestionJobEvent, {"message": "rewritten"}),
    ):
        assert await kms_session.scalar(select(table.id).limit(1)) is not None
        await _rejects(kms_session, statement=update(table).values(**values))
        await _rejects(kms_session, statement=delete(table))


async def test_deleting_a_user_keeps_history_with_null_actor(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await approved_version(kms_session, actor, document.id)
    await kms_session.flush()
    await kms_session.execute(text("DELETE FROM users WHERE id = :id"), {"id": actor.id})
    actors = (
        (
            await kms_session.execute(
                select(KnowledgeApproval.actor_id).where(KnowledgeApproval.version_id == version.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(actors) == 2 and all(a is None for a in actors)
    assert await kms_session.scalar(
        select(KnowledgeAuditLog.id).where(KnowledgeAuditLog.entity_id == version.id).limit(1)
    )


async def test_ingestion_job_constraints(kms_session: AsyncSession) -> None:
    actor = await make_actor(kms_session)
    source = await make_source(kms_session)
    document = await make_document(kms_session, source.id)
    other = await make_document(kms_session, source.id)
    version = await approved_version(kms_session, actor, document.id)
    await _rejects(kms_session, IngestionJob(job_type="chunking"))  # no target
    await _rejects(kms_session, IngestionJob(job_type="crawl_everything", source_id=source.id))
    await _rejects(kms_session, IngestionJob(job_type="chunking", source_id=source.id, progress_percent=101))
    await _rejects(kms_session, IngestionJob(job_type="chunking", source_id=source.id, retry_count=4))
    await _rejects(kms_session, IngestionJob(job_type="chunking", source_id=source.id, status="running"))
    await _rejects(  # failed without an error code
        kms_session,
        IngestionJob(job_type="chunking", source_id=source.id, status="failed", finished_at=text("now()")),
    )
    await _rejects(
        kms_session, IngestionJob(job_type="chunking", document_id=other.id, version_id=version.id)
    )


async def _history_actors(session: AsyncSession, version_id: uuid.UUID) -> tuple[list, list]:
    approvals = await session.execute(
        select(KnowledgeApproval.actor_id).where(KnowledgeApproval.version_id == version_id)
    )
    audits = await session.execute(
        select(KnowledgeAuditLog.actor_id).where(KnowledgeAuditLog.entity_id == version_id)
    )
    return list(approvals.scalars()), list(audits.scalars())


async def test_actor_of_an_existing_user_cannot_be_blanked(kms_session: AsyncSession) -> None:
    """Review finding M1: only the FK's ON DELETE SET NULL may clear an actor, never a direct UPDATE."""
    actor = await make_actor(kms_session)
    other = await make_actor(kms_session)
    document = await make_document(kms_session, (await make_source(kms_session)).id)
    version = await approved_version(kms_session, actor, document.id)
    await kms_session.flush()
    approvals, audits = await _history_actors(kms_session, version.id)
    assert approvals == [actor.id, actor.id] and audits == [actor.id] * 3  # normal creation

    for table in (KnowledgeApproval, KnowledgeAuditLog):
        await _rejects(kms_session, statement=update(table).values(actor_id=None))
        await _rejects(kms_session, statement=update(table).values(actor_id=other.id))
    await _rejects(  # blanking together with any other change is refused too
        kms_session, statement=update(KnowledgeApproval).values(actor_id=None, comment="erased")
    )
    assert await _history_actors(kms_session, version.id) == (approvals, audits)


async def test_deleting_a_user_only_clears_that_users_history(kms_session: AsyncSession) -> None:
    leaving = await make_actor(kms_session)
    staying = await make_actor(kms_session)
    source = await make_source(kms_session)
    v_leaving = await approved_version(kms_session, leaving, (await make_document(kms_session, source.id)).id)
    v_staying = await approved_version(kms_session, staying, (await make_document(kms_session, source.id)).id)
    await kms_session.flush()

    await kms_session.execute(text("DELETE FROM users WHERE id = :id"), {"id": leaving.id})

    approvals, audits = await _history_actors(kms_session, v_leaving.id)
    assert len(approvals) == 2 and len(audits) == 3  # history retained
    assert set(approvals) == {None} and set(audits) == {None}
    assert await _history_actors(kms_session, v_staying.id) == ([staying.id] * 2, [staying.id] * 3)
    # Rows that were legitimately cleared are still append-only.
    await _rejects(
        kms_session,
        statement=update(KnowledgeApproval)
        .where(KnowledgeApproval.version_id == v_leaving.id)
        .values(comment="rewritten"),
    )
    await _rejects(
        kms_session, statement=delete(KnowledgeAuditLog).where(KnowledgeAuditLog.entity_id == v_leaving.id)
    )
    # And the remaining user's rows still cannot be blanked.
    await _rejects(
        kms_session,
        statement=update(KnowledgeAuditLog)
        .where(KnowledgeAuditLog.entity_id == v_staying.id)
        .values(actor_id=None),
    )
