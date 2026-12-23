"""Factories for knowledge-management tests (local *_test database only, see tests/conftest.py).

API tests empty every KMS table (``reset_database`` truncates ``users`` with CASCADE), so KMS
tests never rely on seeded rows: they build their own data on a freshly emptied schema.
"""

import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.session import Database
from app.modules.authentication.principal import AuthenticatedUser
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


async def add_chunks(
    session: AsyncSession, version: KnowledgeDocumentVersion, count: int = 2, *, indexed: bool = True
) -> list[KnowledgeChunk]:
    chunks = [
        KnowledgeChunk(
            document_id=version.document_id,
            version_id=version.id,
            chunk_index=i,
            content=f"chunk {i} of {version.id}",
            content_hash=sha(f"{version.id}-{i}"),
            token_count=4,
            indexing_status="indexed" if indexed else "pending",
            qdrant_collection="knowledge" if indexed else None,
            qdrant_point_id=uuid.uuid4() if indexed else None,
            indexed_at=datetime.now(UTC) if indexed else None,
        )
        for i in range(count)
    ]
    session.add_all(chunks)
    await session.flush()
    return chunks


async def active_version(
    session: AsyncSession,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
    content: str = "v1",
    chunks: int = 2,
) -> tuple[KnowledgeDocumentVersion, list[KnowledgeChunk]]:
    """Run a version through the whole lifecycle: approved -> ingested -> indexed -> active."""
    version = await approved_version(session, actor, document_id, content)
    for status in (VersionStatus.INGESTION_PENDING, VersionStatus.PROCESSING):
        await service.set_pipeline_status(session, None, version.id, status)
    created = await add_chunks(session, version, chunks)
    await service.set_pipeline_status(session, None, version.id, VersionStatus.INDEXED)
    await service.activate_version(session, actor, version.id)
    return version, created
