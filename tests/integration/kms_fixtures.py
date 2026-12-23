"""Factories for knowledge-management tests (local *_test database only, see tests/conftest.py).

API tests empty every KMS table (``reset_database`` truncates ``users`` with CASCADE), so KMS
tests never rely on seeded rows: they build their own data on a freshly emptied schema.
"""

import hashlib
import struct
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.session import Database
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking.models import KnowledgeChunkingRun
from app.modules.embeddings.models import KnowledgeChunkEmbedding, KnowledgeEmbeddingRun
from app.modules.extraction.models import KnowledgeExtraction
from app.modules.indexing.models import KnowledgeIndexingRun, KnowledgeVectorCollection
from app.modules.ingestion.models import IngestionJob
from app.modules.knowledge import service
from app.modules.knowledge.constants import ApprovalStatus, VersionStatus
from app.modules.knowledge.models import (
    KnowledgeAgent,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentVersion,
    KnowledgeSource,
)
from app.modules.users.permissions import Permissions

KMS_TABLES = (
    "knowledge_retrieval_events, knowledge_agent_roles, "
    "knowledge_indexing_runs, knowledge_vector_collections, "
    "knowledge_chunk_embeddings, knowledge_embedding_runs, knowledge_chunking_runs, "
    "knowledge_extractions, ingestion_job_events, ingestion_jobs, knowledge_audit_logs, "
    "knowledge_document_taxonomies, knowledge_taxonomies, knowledge_source_references, "
    "knowledge_agent_access, knowledge_agents, "
    "knowledge_approvals, knowledge_chunks, knowledge_document_versions, knowledge_documents, "
    "knowledge_sources"
)

ALL_PERMISSIONS = frozenset(Permissions)
MANAGER = frozenset({Permissions.KNOWLEDGE_READ, Permissions.KNOWLEDGE_MANAGE, Permissions.AGENTS_MANAGE})
APPROVER = MANAGER | {Permissions.KNOWLEDGE_APPROVE}
READER = frozenset({Permissions.KNOWLEDGE_READ})


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
async def kms_db(settings: Settings, migrated_database: None) -> AsyncIterator[Database]:
    database = Database(settings)
    async with database.engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {KMS_TABLES} CASCADE"))
    yield database
    await database.dispose()


@pytest.fixture
async def kms_session(kms_db: Database) -> AsyncIterator[AsyncSession]:
    async with kms_db.session_factory() as db_session:
        yield db_session


async def make_user(session: AsyncSession) -> uuid.UUID:
    user_id = uuid.uuid4()
    await session.execute(
        text(
            "INSERT INTO users (id, email, password_hash, first_name, last_name) "
            "VALUES (:id, :email, 'not-a-real-hash', 'Kms', 'Tester')"
        ),
        {"id": user_id, "email": f"kms-{user_id.hex[:12]}@example.com"},
    )
    return user_id


def principal(user_id: uuid.UUID, permissions: frozenset[str]) -> AuthenticatedUser:
    return AuthenticatedUser(
        id=user_id,
        email="kms@example.com",
        first_name="Kms",
        last_name="Tester",
        is_verified=True,
        last_login_at=None,
        roles=frozenset(),
        permissions=frozenset(str(p) for p in permissions),
        session_id=uuid.uuid4(),
    )


async def make_actor(session: AsyncSession, permissions: frozenset[str] = APPROVER) -> AuthenticatedUser:
    return principal(await make_user(session), permissions)


async def make_source(session: AsyncSession, **overrides: Any) -> KnowledgeSource:
    suffix = uuid.uuid4().hex[:8]
    values: dict[str, Any] = {
        "name": f"Source {suffix}",
        "slug": f"source-{suffix}",
        "source_type": "website",
        "trust_level": "official",
        "ingestion_method": "manual_upload",
        "status": "active",
        "sensitivity_level": "public",
    }
    source = KnowledgeSource(**(values | overrides))
    session.add(source)
    await session.flush()
    return source


async def make_document(session: AsyncSession, source_id: uuid.UUID, **overrides: Any) -> KnowledgeDocument:
    values: dict[str, Any] = {
        "source_id": source_id,
        "title": "Document",
        "document_type": "article",
        "sensitivity_level": "public",
    }
    document = KnowledgeDocument(**(values | overrides))
    session.add(document)
    await session.flush()
    return document


async def make_agent(session: AsyncSession, **overrides: Any) -> KnowledgeAgent:
    values: dict[str, Any] = {
        "agent_code": f"TEST_{uuid.uuid4().hex[:8].upper()}",
        "name": "Test agent",
        "is_active": True,
        "max_sensitivity_level": "internal",
    }
    agent = KnowledgeAgent(**(values | overrides))
    session.add(agent)
    await session.flush()
    return agent


async def approved_version(
    session: AsyncSession, actor: AuthenticatedUser, document_id: uuid.UUID, content: str = "v1"
) -> KnowledgeDocumentVersion:
    version = await service.register_version(session, actor, document_id, content_hash=sha(content))
    await service.submit_for_approval(session, actor, version.id)
    await service.decide_approval(session, actor, version.id, ApprovalStatus.APPROVED)
    return version


async def make_chunking_run(
    session: AsyncSession, version: KnowledgeDocumentVersion, chunk_count: int = 0, **overrides: Any
) -> KnowledgeChunkingRun:
    """A succeeded extraction plus a current chunking run for ``version`` (Stage 3.6 schema).

    Chunks must belong to a chunking run, so tests that only need chunk rows build this minimal,
    constraint-valid provenance chain (job -> extraction -> run) instead of running the workers.
    """
    document = await session.get(KnowledgeDocument, version.document_id)
    assert document is not None
    now = datetime.now(UTC)
    job = IngestionJob(
        job_type="chunking",
        status="succeeded",
        source_id=document.source_id,
        document_id=version.document_id,
        version_id=version.id,
        started_at=now,
        finished_at=now,
    )
    session.add(job)
    await session.flush()
    marker = uuid.uuid4().hex
    extraction = KnowledgeExtraction(
        job_id=job.id,
        source_id=document.source_id,
        document_id=version.document_id,
        version_id=version.id,
        input_kind="document_version",
        input_format="txt",
        input_sha256=sha(marker),
        input_size=1,
        extractor="txt",
        extractor_version="1",
        engine="test",
        normalizer_version="1",
        quality_version="1",
        status="succeeded",
        storage_provider="local",
        raw_text_key=f"test/{marker}/raw.txt",
        raw_text_sha256=sha(f"{marker}-raw"),
        raw_text_bytes=1,
        normalized_text_key=f"test/{marker}/normalized.txt",
        normalized_text_sha256=sha(f"{marker}-normalized"),
        normalized_text_bytes=1,
        metadata_key=f"test/{marker}/metadata.json",
        metadata_sha256=sha(f"{marker}-metadata"),
        metadata_bytes=2,
    )
    session.add(extraction)
    await session.flush()
    values: dict[str, Any] = {
        "job_id": job.id,
        "source_id": document.source_id,
        "document_id": version.document_id,
        "version_id": version.id,
        "extraction_id": extraction.id,
        "strategy": "structure_recursive",
        "strategy_version": "1.0",
        "tokenizer": "tiktoken/cl100k_base",
        "config": {},
        "config_hash": sha(marker),
        "chunk_count": chunk_count,
        "embeddable_count": chunk_count,
        "parent_count": 0,
        "total_tokens": 4 * chunk_count,
        "offsets_reliable": True,
    }
    run = KnowledgeChunkingRun(**(values | overrides))
    session.add(run)
    await session.flush()
    return run


FIXTURE_SPACE = "test/fixture-space:4"
FIXTURE_COLLECTION = "test_fixture_space"
_FIXTURE_VECTOR = struct.pack("<4f", 0.5, 0.5, 0.5, 0.5)  # unit length, little-endian float32


async def fixture_collection(session: AsyncSession) -> KnowledgeVectorCollection:
    """The database row of a vector collection for fixtures (no Qdrant collection is created)."""
    row = await session.scalar(
        select(KnowledgeVectorCollection).where(KnowledgeVectorCollection.space_key == FIXTURE_SPACE)
    )
    if row is None:
        row = KnowledgeVectorCollection(
            name=FIXTURE_COLLECTION,
            space_key=FIXTURE_SPACE,
            provider="fake",
            model="fixture",
            dimensions=4,
            distance="cosine",
            normalization="l2",
            input_version="1",
            config_version=1,
        )
        session.add(row)
        await session.flush()
    return row


async def mark_verified(
    session: AsyncSession,
    run: KnowledgeChunkingRun,
    chunks: list[KnowledgeChunk],
    *,
    collection: KnowledgeVectorCollection | None = None,
) -> KnowledgeIndexingRun:
    """Record ``chunks`` as embedded and verified in Qdrant, as the Stage 3.6/3.7 workers would.

    Retrieval serves only chunks of a verified indexing run (Stage 3.8.2), so access tests that
    skip the workers build this constraint-valid chain: embedding run -> chunk embeddings ->
    verified indexing run. Earlier current/verified runs of the version are superseded first.
    """
    collection = collection or await fixture_collection(session)
    now = datetime.now(UTC)
    job = IngestionJob(
        job_type="indexing",
        status="succeeded",
        version_id=run.version_id,
        document_id=run.document_id,
        source_id=run.source_id,
        started_at=now,
        finished_at=now,
    )
    session.add(job)
    await session.execute(
        update(KnowledgeEmbeddingRun)
        .where(
            KnowledgeEmbeddingRun.version_id == run.version_id,
            KnowledgeEmbeddingRun.space_key == collection.space_key,
            KnowledgeEmbeddingRun.status == "current",
        )
        .values(status="superseded", superseded_at=now)
    )
    await session.execute(
        update(KnowledgeIndexingRun)
        .where(
            KnowledgeIndexingRun.version_id == run.version_id,
            KnowledgeIndexingRun.collection_id == collection.id,
            KnowledgeIndexingRun.status == "verified",
        )
        .values(status="superseded", superseded_at=now)
    )
    await session.flush()
    erun = KnowledgeEmbeddingRun(
        job_id=job.id,
        chunking_run_id=run.id,
        version_id=run.version_id,
        provider=collection.provider,
        model=collection.model,
        dimensions=collection.dimensions,
        space_key=collection.space_key,
        input_version=collection.input_version,
        tokenizer="fixture",
        normalization="l2",
        chunk_count=len(chunks),
        embedded_count=len(chunks),
        reused_count=0,
        input_tokens=0,
        request_count=0,
        retry_count=0,
        failed_batch_count=0,
        duration_ms=0,
    )
    session.add(erun)
    await session.flush()
    session.add_all(
        KnowledgeChunkEmbedding(
            embedding_run_id=erun.id,
            chunking_run_id=run.id,
            chunk_id=chunk.id,
            space_key=collection.space_key,
            dimensions=collection.dimensions,
            input_sha256=chunk.content_hash,
            vector=_FIXTURE_VECTOR,
            vector_sha256=hashlib.sha256(_FIXTURE_VECTOR).hexdigest(),
        )
        for chunk in chunks
    )
    indexing = KnowledgeIndexingRun(
        job_id=job.id,
        embedding_run_id=erun.id,
        chunking_run_id=run.id,
        version_id=run.version_id,
        collection_id=collection.id,
        status="verified",
        point_count=len(chunks),
        upserted_count=len(chunks),
        verified_count=len(chunks),
        verified_at=now,
    )
    session.add(indexing)
    await session.flush()
    return indexing


async def add_chunks(
    session: AsyncSession,
    version: KnowledgeDocumentVersion,
    count: int = 2,
    *,
    indexed: bool = True,
    run: KnowledgeChunkingRun | None = None,
    collection: KnowledgeVectorCollection | None = None,
) -> list[KnowledgeChunk]:
    if run is None:
        run = await make_chunking_run(session, version, count)
    chunks = [
        KnowledgeChunk(
            document_id=version.document_id,
            version_id=version.id,
            chunking_run_id=run.id,
            chunk_type="text",
            chunk_index=i,
            content=f"chunk {i} of {version.id}",
            content_hash=sha(f"{version.id}-{i}"),
            token_count=4,
            indexing_status="indexed" if indexed else "pending",
            qdrant_collection=FIXTURE_COLLECTION if indexed else None,
            qdrant_point_id=uuid.uuid4() if indexed else None,
            indexed_at=datetime.now(UTC) if indexed else None,
        )
        for i in range(count)
    ]
    session.add_all(chunks)
    await session.flush()
    if indexed:
        await mark_verified(session, run, chunks, collection=collection)
    return chunks


async def active_version(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    content: str = "v1",
    chunks: int = 2,
    collection: KnowledgeVectorCollection | None = None,
) -> tuple[KnowledgeDocumentVersion, list[KnowledgeChunk]]:
    """Run a version through the whole lifecycle: approved -> ingested -> indexed -> active."""
    version = await approved_version(session, actor, document_id, content)
    for status in (VersionStatus.INGESTION_PENDING, VersionStatus.PROCESSING):
        await service.set_pipeline_status(session, None, version.id, status)
    created = await add_chunks(session, version, chunks, collection=collection)
    await service.set_pipeline_status(session, None, version.id, VersionStatus.INDEXED)
    await service.activate_version(session, actor, version.id)
    return version, created
