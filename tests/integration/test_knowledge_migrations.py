"""KMS migrations 0003/0004 (plus 0005 crawl tables, 0006 content extraction, 0007 chunking and
embeddings, 0008 Qdrant indexing): upgrade,
downgrade, seed idempotence, Stage 2 compatibility.

Runs only against the local *_test database (guarded in tests/conftest.py). Downgrades here
are destructive by nature and must never be run against Neon or production.
"""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import text

from alembic import command
from app.core.config import Settings
from app.database.session import Database
from tests.integration.kms_fixtures import KMS_TABLES

pytestmark = pytest.mark.postgres

STAGE2_TABLES = {
    "users",
    "roles",
    "permissions",
    "user_roles",
    "role_permissions",
    "refresh_tokens",
    "login_attempts",
    "audit_logs",
}
KMS_TABLE_SET = {t.strip() for t in KMS_TABLES.split(",")}
CRAWL_TABLES = {
    "website_crawl_configs",
    "website_crawl_jobs",
    "website_crawl_job_events",
    "website_crawl_pages",
}
EXTRACTION_TABLES = {"knowledge_extractions"}
LATER_TABLES = CRAWL_TABLES | EXTRACTION_TABLES
HEAD = "0008_qdrant_indexing"
CRAWL = "0005_website_crawling"
SEED = "0004_kms_seed"


def _config() -> Config:
    config = Config("alembic.ini")
    config.attributes["configure_logger"] = False
    return config


def _query(settings: Settings, sql: str, **params: Any) -> list[tuple]:
    async def run() -> list[tuple]:
        database = Database(settings)
        try:
            async with database.engine.begin() as conn:
                result = await conn.execute(text(sql), params)
                return [tuple(r) for r in result.all()] if result.returns_rows else []
        finally:
            await database.dispose()

    return asyncio.run(run())


def _tables(settings: Settings) -> set[str]:
    return {r[0] for r in _query(settings, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}


def _revision(settings: Settings) -> str:
    return _query(settings, "SELECT version_num FROM alembic_version")[0][0]


@pytest.fixture
def clean_head(settings: Settings, migrated_database: None) -> Iterator[Settings]:
    """Start from head with empty KMS tables; always leave the database at head."""
    _query(settings, f"TRUNCATE {KMS_TABLES} CASCADE")
    command.downgrade(_config(), "0003_kms_schema")
    command.upgrade(_config(), "head")
    try:
        yield settings
    finally:
        command.upgrade(_config(), "head")


def test_head_has_all_tables_and_conservative_seed(clean_head: Settings) -> None:
    s = clean_head
    assert _revision(s) == HEAD
    assert STAGE2_TABLES | KMS_TABLE_SET | LATER_TABLES <= _tables(s)

    sources = _query(s, "SELECT slug, status, canonical_source_id IS NOT NULL FROM knowledge_sources")
    assert len(sources) == 10
    assert {status for _, status, _ in sources} == {"pending_review"}  # nothing approved
    assert sum(has_canonical for *_, has_canonical in sources) == 5  # platforms -> canonical show

    agents = _query(s, "SELECT agent_code, is_active, max_sensitivity_level FROM knowledge_agents ORDER BY 1")
    assert agents == [
        (code, False, "public") for code in ("COACHING", "LEARNING", "OWNER", "PLATFORM", "SALES")
    ]
    assert _query(s, "SELECT count(*) FROM knowledge_agent_access") == [(0,)]  # default deny
    assert _query(s, "SELECT count(*) FROM knowledge_documents") == [(0,)]

    holders = _query(
        s,
        "SELECT r.name FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
        "JOIN permissions p ON p.id = rp.permission_id WHERE p.code = 'knowledge.approve' ORDER BY 1",
    )
    assert holders == [("owner",), ("super_admin",)]


def test_seed_is_idempotent(clean_head: Settings) -> None:
    s = clean_head
    counts = "SELECT (SELECT count(*) FROM knowledge_sources), (SELECT count(*) FROM knowledge_agents), "
    counts += "(SELECT count(*) FROM permissions), (SELECT count(*) FROM role_permissions)"
    before = _query(s, counts)
    command.stamp(_config(), "0003_kms_schema")  # pretend the seed never ran, rows still present
    command.upgrade(_config(), SEED)  # re-run only the seed (later tables already exist)
    command.stamp(_config(), "head")
    assert _query(s, counts) == before


def test_seed_does_not_overwrite_existing_rows(clean_head: Settings) -> None:
    s = clean_head
    _query(s, "UPDATE knowledge_agents SET name = 'Renamed by owner' WHERE agent_code = 'OWNER'")
    command.stamp(_config(), "0003_kms_schema")
    command.upgrade(_config(), SEED)
    command.stamp(_config(), "head")
    assert _query(s, "SELECT name FROM knowledge_agents WHERE agent_code = 'OWNER'") == [
        ("Renamed by owner",)
    ]


def test_downgrade_to_stage2_keeps_stage2_data_and_upgrade_restores(clean_head: Settings) -> None:
    s = clean_head
    user_id = uuid.uuid4()
    _query(
        s,
        "INSERT INTO users (id, email, password_hash, first_name, last_name) "
        "VALUES (:id, :email, 'not-a-real-hash', 'Stage', 'Two')",
        id=user_id,
        email=f"stage2-{user_id.hex[:8]}@example.com",
    )
    try:
        command.downgrade(_config(), "0002_seed_roles_permissions")
        assert _revision(s) == "0002_seed_roles_permissions"
        tables = _tables(s)
        assert not ((KMS_TABLE_SET | LATER_TABLES) & tables)
        assert STAGE2_TABLES <= tables
        assert _query(s, "SELECT count(*) FROM users WHERE id = :id", id=user_id) == [(1,)]
        assert _query(s, "SELECT count(*) FROM permissions") == [(10,)]  # knowledge.approve removed
        functions = _query(s, "SELECT count(*) FROM pg_proc WHERE proname LIKE 'kms\\_%'")
        assert functions == [(0,)]

        command.upgrade(_config(), "head")
        assert _revision(s) == HEAD
        assert LATER_TABLES <= _tables(s)
        assert _query(s, "SELECT count(*) FROM permissions") == [(11,)]
        assert _query(s, "SELECT count(*) FROM users WHERE id = :id", id=user_id) == [(1,)]
    finally:
        _query(s, "DELETE FROM users WHERE id = :id", id=user_id)


def test_seed_downgrade_refuses_to_drop_owner_configured_access_rules(clean_head: Settings) -> None:
    s = clean_head
    _query(
        s,
        "INSERT INTO knowledge_agent_access (id, agent_id, source_id, access_level) "
        "SELECT gen_random_uuid(), a.id, src.id, 'metadata' FROM knowledge_agents a, knowledge_sources src "
        "WHERE a.agent_code = 'PLATFORM' AND src.slug = 'doctorsarahhensley-website'",
    )
    with pytest.raises(RuntimeError, match="access rule"):
        command.downgrade(_config(), "0003_kms_schema")
    assert _revision(s) == HEAD  # the whole downgrade (0005, 0006 included) was rolled back
    assert LATER_TABLES <= _tables(s)
    assert _query(s, "SELECT count(*) FROM knowledge_agent_access") == [(1,)]
    _query(s, "DELETE FROM knowledge_agent_access")


# --- 0006 content extraction ---------------------------------------------------------------------

_JOB_COLUMNS = (
    "SELECT column_name FROM information_schema.columns WHERE table_name = 'ingestion_jobs' "
    "AND column_name IN ('page_id', 'lease_expires_at', 'heartbeat_at') ORDER BY 1"
)
_PENDING_JOB = (
    "INSERT INTO ingestion_jobs (id, job_type, status, source_id) "
    "SELECT :id, 'text_extraction', :status, id FROM knowledge_sources LIMIT 1"
)


def test_0006_adds_extraction_schema_and_downgrade_restores_stage_3_4(clean_head: Settings) -> None:
    s = clean_head
    assert _query(s, _JOB_COLUMNS) == [("heartbeat_at",), ("lease_expires_at",), ("page_id",)]
    triggers = _query(
        s,
        "SELECT tgname FROM pg_trigger "
        "WHERE tgrelid = 'knowledge_extractions'::regclass AND NOT tgisinternal",
    )
    assert triggers == [("trg_knowledge_extractions_append_only",)]
    pending = uuid.uuid4()
    _query(s, _PENDING_JOB, id=pending, status="pending")  # the widened CHECK accepts 'pending'
    _query(s, "DELETE FROM ingestion_jobs WHERE id = :id", id=pending)

    command.downgrade(_config(), CRAWL)
    try:
        assert _revision(s) == CRAWL
        assert not (EXTRACTION_TABLES & _tables(s))
        assert CRAWL_TABLES <= _tables(s)
        assert _query(s, _JOB_COLUMNS) == []
        with pytest.raises(Exception, match="ck_ingestion_jobs_status_valid"):
            _query(s, _PENDING_JOB, id=uuid.uuid4(), status="pending")  # Stage 3.1 CHECK restored
    finally:
        command.upgrade(_config(), "head")
    assert _revision(s) == HEAD
    assert EXTRACTION_TABLES <= _tables(s)


def test_0006_downgrade_refuses_while_jobs_are_pending(clean_head: Settings) -> None:
    s = clean_head
    job_id = uuid.uuid4()
    _query(s, _PENDING_JOB, id=job_id, status="pending")
    try:
        with pytest.raises(Exception, match="ck_ingestion_jobs_status_valid"):
            command.downgrade(_config(), CRAWL)
        assert _revision(s) == HEAD  # rolled back as a whole
        assert EXTRACTION_TABLES <= _tables(s)
    finally:
        _query(s, "DELETE FROM ingestion_jobs WHERE id = :id", id=job_id)


# --- 0007 chunking and embeddings ----------------------------------------------------------------

EXTRACTION = "0006_content_extraction"
CHUNKING_TABLES = {"knowledge_chunking_runs", "knowledge_embedding_runs", "knowledge_chunk_embeddings"}
_CHUNK_COLUMNS = (
    "SELECT column_name FROM information_schema.columns WHERE table_name = 'knowledge_chunks' "
    "AND column_name IN ('chunking_run_id', 'chunk_type', 'parent_chunk_id', 'page_start', 'page_end') "
    "ORDER BY 1"
)
_CHUNK_CONSTRAINTS = (
    "SELECT conname FROM pg_constraint WHERE conrelid = 'knowledge_chunks'::regclass "
    "AND conname LIKE 'uq_knowledge_chunks_%' ORDER BY 1"
)


def _approved_version(settings: Settings) -> uuid.UUID:
    """An approved version (the chunk trigger requires one), built with the Stage 3.1 services."""
    from tests.integration.kms_fixtures import approved_version, make_actor, make_document, make_source

    async def run() -> uuid.UUID:
        database = Database(settings)
        try:
            async with database.session_factory() as session:
                actor = await make_actor(session)
                document = await make_document(session, (await make_source(session)).id)
                version = await approved_version(session, actor, document.id)
                await session.commit()
                return version.id
        finally:
            await database.dispose()

    return asyncio.run(run())


def _add_chunk_at_head(settings: Settings) -> None:
    from app.modules.knowledge.models import KnowledgeDocumentVersion
    from tests.integration.kms_fixtures import add_chunks

    version_id = _approved_version(settings)

    async def run() -> None:
        database = Database(settings)
        try:
            async with database.session_factory() as session:
                version = await session.get(KnowledgeDocumentVersion, version_id)
                assert version is not None
                await add_chunks(session, version, 1, indexed=False)
                await session.commit()
        finally:
            await database.dispose()

    asyncio.run(run())


def test_0007_adds_chunking_schema_and_downgrade_restores_stage_3_5(clean_head: Settings) -> None:
    s = clean_head
    assert CHUNKING_TABLES <= _tables(s)
    assert _query(s, _CHUNK_COLUMNS) == [
        ("chunk_type",),
        ("chunking_run_id",),
        ("page_end",),
        ("page_start",),
        ("parent_chunk_id",),
    ]
    assert ("uq_knowledge_chunks_run_chunk_index",) in _query(s, _CHUNK_CONSTRAINTS)
    triggers = _query(
        s,
        "SELECT tgrelid::regclass::text, tgname FROM pg_trigger "
        "WHERE tgrelid::regclass::text IN ('knowledge_chunking_runs', 'knowledge_embedding_runs', "
        "'knowledge_chunk_embeddings') AND NOT tgisinternal ORDER BY 1",
    )
    assert triggers == [
        ("knowledge_chunk_embeddings", "trg_knowledge_chunk_embeddings_append_only"),
        ("knowledge_chunking_runs", "trg_knowledge_chunking_runs_protect"),
        ("knowledge_embedding_runs", "trg_knowledge_embedding_runs_protect"),
    ]

    command.downgrade(_config(), EXTRACTION)
    try:
        assert _revision(s) == EXTRACTION
        assert not (CHUNKING_TABLES & _tables(s))
        assert _query(s, _CHUNK_COLUMNS) == []
        assert ("uq_knowledge_chunks_version_id_chunk_index",) in _query(
            s, _CHUNK_CONSTRAINTS
        )  # Stage 3.1 rule
        assert EXTRACTION_TABLES <= _tables(s)
    finally:
        command.upgrade(_config(), "head")
    assert _revision(s) == HEAD and CHUNKING_TABLES <= _tables(s)


def test_0007_downgrade_refuses_while_chunks_exist(clean_head: Settings) -> None:
    s = clean_head
    _add_chunk_at_head(s)
    try:
        with pytest.raises(RuntimeError, match="knowledge_chunks has 1 row"):
            command.downgrade(_config(), EXTRACTION)
        assert _revision(s) == HEAD  # nothing changed
        assert CHUNKING_TABLES <= _tables(s)
        assert _query(s, "SELECT count(*) FROM knowledge_chunks") == [(1,)]
    finally:
        _query(s, f"TRUNCATE {KMS_TABLES} CASCADE")


def test_0007_upgrade_refuses_while_stage_3_1_chunks_exist(clean_head: Settings) -> None:
    s = clean_head
    version_id = _approved_version(s)
    command.downgrade(_config(), EXTRACTION)
    try:
        _query(
            s,
            "INSERT INTO knowledge_chunks (id, document_id, version_id, chunk_index, content, content_hash) "
            "SELECT gen_random_uuid(), document_id, id, 0, 'legacy', repeat('a', 64) "
            "FROM knowledge_document_versions WHERE id = :id",
            id=version_id,
        )
        with pytest.raises(RuntimeError, match="knowledge_chunks has 1 row"):
            command.upgrade(_config(), "head")
        assert _revision(s) == EXTRACTION  # the legacy chunk was not touched
        assert _query(s, "SELECT content FROM knowledge_chunks") == [("legacy",)]
    finally:
        _query(
            s, f"TRUNCATE {', '.join(sorted(KMS_TABLE_SET - CHUNKING_TABLES - INDEXING_TABLES))} CASCADE"
        )  # 0006 tables
        command.upgrade(_config(), "head")


# --- 0008 Qdrant indexing ------------------------------------------------------------------------

CHUNKING = "0007_chunking_embeddings"
INDEXING_TABLES = {"knowledge_vector_collections", "knowledge_indexing_runs"}
_HAS_TARGET = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_ingestion_jobs_has_target'"
)
_JOB_INDEXES = (
    "SELECT indexname FROM pg_indexes WHERE tablename = 'ingestion_jobs' AND indexname IN "
    "('uq_ingestion_jobs_active_indexing_version', 'uq_ingestion_jobs_active_deletion_version', "
    "'uq_ingestion_jobs_active_reindex_collection') ORDER BY 1"
)
_COLLECTION = (
    "INSERT INTO knowledge_vector_collections (id, name, space_key, provider, model, dimensions, distance, "
    "normalization, input_version, config_version, status) VALUES (gen_random_uuid(), 'test_c_16_abc', "
    "'fake:m:16:in1', 'fake', 'm', 16, 'cosine', 'l2', '1', 1, 'active')"
)


def test_0008_adds_indexing_schema_and_downgrade_restores_stage_3_6(clean_head: Settings) -> None:
    s = clean_head
    assert INDEXING_TABLES <= _tables(s)
    assert "collection_id" in _query(s, _HAS_TARGET)[0][0]
    assert len(_query(s, _JOB_INDEXES)) == 3
    triggers = _query(
        s,
        "SELECT tgrelid::regclass::text, tgname FROM pg_trigger WHERE tgrelid::regclass::text IN "
        "('knowledge_vector_collections', 'knowledge_indexing_runs') AND NOT tgisinternal ORDER BY 1",
    )
    assert triggers == [
        ("knowledge_indexing_runs", "trg_knowledge_indexing_runs_no_delete"),
        ("knowledge_vector_collections", "trg_knowledge_vector_collections_no_delete"),
    ]

    command.downgrade(_config(), CHUNKING)
    try:
        assert _revision(s) == CHUNKING
        assert not (INDEXING_TABLES & _tables(s))
        assert "collection_id" not in _query(s, _HAS_TARGET)[0][0]
        assert _query(s, _JOB_INDEXES) == []
        assert CHUNKING_TABLES <= _tables(s)  # Stage 3.6 untouched
    finally:
        command.upgrade(_config(), "head")
    assert _revision(s) == HEAD and INDEXING_TABLES <= _tables(s)


def test_0008_keeps_history_and_downgrade_refuses_while_it_exists(clean_head: Settings) -> None:
    s = clean_head
    _query(s, _COLLECTION)
    try:
        with pytest.raises(Exception, match="rows cannot be deleted"):
            _query(s, "DELETE FROM knowledge_vector_collections")
        with pytest.raises(RuntimeError, match="indexing history exists"):
            command.downgrade(_config(), CHUNKING)
        assert _revision(s) == HEAD  # nothing changed
        assert _query(s, "SELECT count(*) FROM knowledge_vector_collections") == [(1,)]
    finally:
        _query(s, f"TRUNCATE {KMS_TABLES} CASCADE")
