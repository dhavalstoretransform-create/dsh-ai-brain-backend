"""Stage 3.7 indexing, cleanup and reconciliation workers against the local *_test database and
the local Qdrant container.

Real extraction -> chunking -> fake embeddings (16 dims) -> real Qdrant. Every collection uses
a per-test ``test_kms_<hex>`` prefix and is deleted afterwards. No external network.
"""

import hashlib
import math
import struct
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models as qm
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.config import get_settings
from app.core.exceptions import ConflictError, PermissionDeniedError
from app.database.session import Database
from app.integrations.qdrant.client import QdrantConnection
from app.integrations.qdrant.index import QdrantVectorIndex, map_error
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.embeddings.models import KnowledgeChunkEmbedding
from app.modules.indexing import service as indexing_service
from app.modules.indexing.collections import collection_name
from app.modules.indexing.models import KnowledgeIndexingRun, KnowledgeVectorCollection
from app.modules.indexing.points import point_id
from app.modules.indexing.policy import cleanup_refusal
from app.modules.indexing.worker import CleanupWorker, IndexingLimits, IndexingWorker, ReconcileWorker
from app.modules.ingestion.models import IngestionJob
from app.modules.knowledge import service as knowledge_service
from app.modules.knowledge.access import authorize_chunk_ids
from app.modules.knowledge.constants import AccessLevel, ApprovalStatus
from app.modules.knowledge.models import KnowledgeChunk, KnowledgeDocument, KnowledgeDocumentVersion
from app.modules.vector_store.base import VectorRecord
from tests.integration.kms_fixtures import MANAGER, READER, make_actor, make_agent
from tests.integration.test_chunking_embedding_worker import DOC, OTHER
from tests.integration.test_chunking_embedding_worker import Env as ChunkEnv
from tests.integration.test_extraction_worker import Env as ExtractionEnv

pytestmark = [pytest.mark.postgres, pytest.mark.qdrant, pytest.mark.anyio]

DIMS = 16


class Crash(BaseException):
    """Stands in for the process dying: not caught by the worker's ``except Exception``."""


class ScriptedIndex:
    """Delegates to the real index; ``script[method]`` may raise or alter a call."""

    def __init__(self, inner: QdrantVectorIndex, **script: Callable[..., Any]):
        self.inner = inner
        self.script = script
        self.calls: dict[str, int] = {}

    def __getattr__(self, name: str) -> Any:
        target = getattr(self.inner, name)

        async def call(*args: Any, **kwargs: Any) -> Any:
            self.calls[name] = self.calls.get(name, 0) + 1
            hook = self.script.get(name)
            if hook is not None:
                return await hook(self.calls[name], target, *args, **kwargs)
            return await target(*args, **kwargs)

        return call


@dataclass
class Env:
    chunks: ChunkEnv
    client: AsyncQdrantClient
    index: QdrantVectorIndex
    prefix: str

    @property
    def db(self) -> Database:
        return self.chunks.db

    @property
    def actor(self) -> AuthenticatedUser:
        return self.chunks.actor

    @property
    def base(self) -> ExtractionEnv:
        return self.chunks.base

    def limits(self, **overrides: Any) -> IndexingLimits:
        values: dict[str, Any] = {
            "batch_size": 4,
            "max_attempts": 2,
            "collection_prefix": self.prefix,
            "backoff_base_seconds": 0.001,
            "backoff_max_seconds": 0.01,
        }
        return IndexingLimits(**(values | overrides))

    def _worker(self, cls: type, index: Any, worker_id: str, **limits: Any) -> Any:
        return cls(
            self.db.session_factory, index or self.index, limits=self.limits(**limits), worker_id=worker_id
        )

    def indexer(self, index: Any = None, worker_id: str = "indexer-a", **limits: Any) -> IndexingWorker:
        return self._worker(IndexingWorker, index, worker_id, **limits)

    def cleaner(self, index: Any = None) -> CleanupWorker:
        return self._worker(CleanupWorker, index, "cleaner-a")

    def reconciler(self, index: Any = None) -> ReconcileWorker:
        return self._worker(ReconcileWorker, index, "reconciler-a")

    async def actor_with(self, permissions: frozenset[str]) -> AuthenticatedUser:
        async with self.db.session_factory() as session:
            actor = await make_actor(session, permissions)
            await session.commit()
            return actor

    async def embed(self, crun_id: uuid.UUID) -> uuid.UUID:
        job_id = await self.chunks.request_embedding(crun_id)
        assert await self.chunks.embedder().run_once() == job_id
        job = await self.get(IngestionJob, job_id)
        assert job.status == "succeeded", job.error_code
        return uuid.UUID(job.result_summary["embedding_run_id"])

    async def embedded(self) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
        """(version, chunking run, embedding run) of a fresh document."""
        version_id, crun_id = await self.chunks.chunked()
        return version_id, crun_id, await self.embed(crun_id)

    async def request(self, erun_id: uuid.UUID, actor: AuthenticatedUser | None = None) -> uuid.UUID:
        async with self.db.session_factory() as session:
            job = await indexing_service.request_indexing(session, actor or self.actor, erun_id)
            return job.id

    async def run(self, job_id: uuid.UUID, worker: Any = None) -> IngestionJob:
        assert await (worker or self.indexer()).run_once() == job_id
        return await self.get(IngestionJob, job_id)

    async def index_run(self, erun_id: uuid.UUID) -> tuple[IngestionJob, KnowledgeIndexingRun]:
        job = await self.run(await self.request(erun_id))
        assert job.status == "succeeded", (job.error_code, job.error_message)
        return job, await self.get(KnowledgeIndexingRun, uuid.UUID(job.result_summary["indexing_run_id"]))

    async def indexed(self) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, KnowledgeIndexingRun]:
        version_id, crun_id, erun_id = await self.embedded()
        _, run = await self.index_run(erun_id)
        return version_id, crun_id, erun_id, run

    async def collection(self, run: KnowledgeIndexingRun) -> KnowledgeVectorCollection:
        return await self.get(KnowledgeVectorCollection, run.collection_id)

    async def points(self, name: str) -> dict[str, qm.Record]:
        records, offset = [], None
        while True:
            page, offset = await self.client.scroll(
                name, limit=256, offset=offset, with_payload=True, with_vectors=True
            )
            records.extend(page)
            if offset is None:
                return {str(r.id): r for r in records}

    async def expected_ids(self, erun_id: uuid.UUID, space_key: str) -> set[str]:
        rows = await self.chunks.rows(KnowledgeChunkEmbedding, embedding_run_id=erun_id)
        return {point_id(space_key, r.chunk_id) for r in rows}

    async def reconcile(
        self, collection_id: uuid.UUID, actor: AuthenticatedUser | None = None, **opts: Any
    ) -> dict:
        async with self.db.session_factory() as session:
            job = await indexing_service.request_reconcile(
                session, actor or self.actor, collection_id, **opts
            )
        job = await self.run(job.id, self.reconciler())
        assert job.status == "succeeded", (job.error_code, job.error_message)
        return job.result_summary

    async def cleanup(self, run_id: uuid.UUID, actor: AuthenticatedUser | None = None) -> IngestionJob:
        async with self.db.session_factory() as session:
            job = await indexing_service.request_cleanup(session, actor or self.actor, run_id)
        return await self.run(job.id, self.cleaner())

    async def activate(self, version_id: uuid.UUID, actor: AuthenticatedUser | None = None) -> Any:
        version = await self.get(KnowledgeDocumentVersion, version_id)
        async with self.db.session_factory() as session:
            return await indexing_service.activate_version(
                session, actor or self.actor, version.document_id, version_id
            )

    async def new_version(self, document_id: uuid.UUID, data: bytes) -> uuid.UUID:
        """A second approved, extracted version of an existing document."""
        storage = self.base.storage
        async with self.db.session_factory() as session:
            key = f"documents/{document_id}/{uuid.uuid4().hex}.txt"
            staged = self.base.root.parent / f"staged-{uuid.uuid4().hex}"
            staged.write_bytes(data)
            await storage.put_object(key, staged, content_type="text/plain")
            version = await knowledge_service.register_version(
                session,
                self.actor,
                document_id,
                content_hash=hashlib.sha256(data).hexdigest(),
                stored_file=knowledge_service.StoredFile(
                    storage_provider="local",
                    storage_key=key,
                    mime_type="text/plain",
                    file_size_bytes=len(data),
                ),
            )
            version.metadata_ = {"scan_status": "not_scanned", "detected_format": "txt"}
            await knowledge_service.submit_for_approval(session, self.actor, version.id)
            await knowledge_service.decide_approval(session, self.actor, version.id, ApprovalStatus.APPROVED)
            await session.commit()
            version_id = version.id
        await self.base.request(document_id, version_id)
        await self.base.worker().run_once()
        return version_id

    async def chunk_version(self, version_id: uuid.UUID, config: Any = None) -> uuid.UUID:
        version = await self.get(KnowledgeDocumentVersion, version_id)
        job_id = await self.chunks.request_chunking(
            version.document_id, version_id, *([config] if config else [])
        )
        assert await self.chunks.chunker().run_once() == job_id
        job = await self.get(IngestionJob, job_id)
        assert job.status == "succeeded", job.error_code
        return uuid.UUID(job.result_summary["chunking_run_id"])

    async def get(self, model: Any, ident: uuid.UUID) -> Any:
        return await self.base.get(model, ident)

    async def sql(self, statement: str, **params: Any) -> Any:
        return await self.base.sql(statement, **params)

    async def scalar(self, statement: str, **params: Any) -> Any:
        return await self.base.scalar(statement, **params)


@pytest.fixture
async def qdrant_client() -> AsyncIterator[AsyncQdrantClient]:
    connection = QdrantConnection(get_settings())
    try:
        yield connection.client
    finally:
        await connection.close()


@pytest.fixture
async def env(kms_db: Database, tmp_path: Path, qdrant_client: AsyncQdrantClient) -> AsyncIterator[Env]:
    async with kms_db.session_factory() as session:
        actor = await make_actor(session)
        await session.commit()
    root = tmp_path / "storage"
    root.mkdir()
    prefix = f"test_kms_{uuid.uuid4().hex[:10]}"
    try:
        yield Env(
            ChunkEnv(ExtractionEnv(kms_db, root, actor)),
            qdrant_client,
            QdrantVectorIndex(qdrant_client),
            prefix,
        )
    finally:
        for collection in (await qdrant_client.get_collections()).collections:
            if collection.name.startswith(prefix + "_"):
                await qdrant_client.delete_collection(collection.name)


async def corrupt_vector(env: Env, erun_id: uuid.UUID, values: list[float], *, fix_checksum: bool) -> None:
    """Rewrite one stored vector behind the append-only trigger (simulated storage corruption)."""
    packed = struct.pack(f"<{len(values)}f", *values)
    checksum = ", vector_sha256 = :sha" if fix_checksum else ""
    async with env.db.session_factory() as session, session.begin():
        await session.execute(text("ALTER TABLE knowledge_chunk_embeddings DISABLE TRIGGER USER"))
        await session.execute(
            text(
                f"UPDATE knowledge_chunk_embeddings SET vector = :v{checksum} WHERE id = "
                "(SELECT id FROM knowledge_chunk_embeddings WHERE embedding_run_id = :r ORDER BY id LIMIT 1)"
            ),
            {"v": packed, "sha": hashlib.sha256(packed).hexdigest(), "r": erun_id},
        )
        await session.execute(text("ALTER TABLE knowledge_chunk_embeddings ENABLE TRIGGER USER"))


# --- Indexing ------------------------------------------------------------------------------------


async def test_indexing_end_to_end_writes_verified_points_and_never_activates(env: Env) -> None:
    version_id, crun_id, erun_id = await env.embedded()
    document_before = await env.get(
        KnowledgeDocument, (await env.get(KnowledgeDocumentVersion, version_id)).document_id
    )
    job, run = await env.index_run(erun_id)
    row = await env.collection(run)
    assert row.name.startswith(env.prefix + "_fake-embedding-v1_16_") and row.dimensions == DIMS
    assert (row.distance, row.status) == ("cosine", "active") and row.qdrant_verified_at is not None

    info = await env.client.get_collection(row.name)
    assert info.config.params.vectors.size == DIMS
    assert info.config.params.vectors.distance == qm.Distance.COSINE
    assert info.config.metadata["managed_by"] == "dsh-ai-brain"
    assert info.config.metadata["space_key"] == row.space_key
    assert set(info.payload_schema) == {
        "source_id",
        "document_id",
        "version_id",
        "chunk_id",
        "embedding_run_id",
    }

    embeddings = {
        e.chunk_id: e for e in await env.chunks.rows(KnowledgeChunkEmbedding, embedding_run_id=erun_id)
    }
    points = await env.points(row.name)
    assert set(points) == await env.expected_ids(erun_id, row.space_key)
    assert (run.status, run.point_count, run.verified_count) == ("verified", len(points), len(points))
    assert run.batch_count == math.ceil(len(points) / 4) and run.verified_at is not None
    for record in points.values():
        payload = record.payload
        chunk_id = uuid.UUID(payload["chunk_id"])
        assert payload["vector_sha256"] == embeddings[chunk_id].vector_sha256
        assert payload["version_id"] == str(version_id) and payload["chunking_run_id"] == str(crun_id)
        assert not {"content", "text", "chunk_text", "notes"} & set(payload)  # provenance only
        assert math.isclose(math.sumprod(record.vector, record.vector), 1.0, abs_tol=1e-4)

    chunks = {c.id: c for c in await env.chunks.rows(KnowledgeChunk, chunking_run_id=crun_id)}
    for chunk_id in embeddings:
        chunk = chunks[chunk_id]
        assert (chunk.indexing_status, chunk.qdrant_collection) == ("indexed", row.name)
        assert str(chunk.qdrant_point_id) == point_id(row.space_key, chunk_id) and chunk.indexed_at
    assert all(c.indexing_status == "pending" for c in chunks.values() if c.id not in embeddings)  # parents

    version = await env.get(KnowledgeDocumentVersion, version_id)
    document = await env.get(KnowledgeDocument, version.document_id)
    assert version.status == "indexed"  # never 'active'
    assert (document.status, document.current_version_id) == (document_before.status, None)
    assert job.result_summary["version_status"] == ["ingestion_pending", "processing", "indexed"]
    assert "indexing.completed" in await env.base.audit(version_id)


async def test_repeating_indexing_reverifies_without_duplicates(env: Env) -> None:
    _, _, erun_id, run = await env.indexed()
    row = await env.collection(run)
    before = await env.points(row.name)
    job, again = await env.index_run(erun_id)
    assert again.id == run.id and again.status == "verified"
    assert job.result_summary["reverified"] is True and job.result_summary["upserted"] == 0
    assert set(await env.points(row.name)) == set(before)
    assert await env.scalar("SELECT count(*) FROM knowledge_indexing_runs") == 1
    assert await env.scalar("SELECT count(*) FROM knowledge_vector_collections") == 1


async def test_a_crash_after_upsert_is_recovered_by_lease_takeover(env: Env) -> None:
    version_id, _, erun_id = await env.embedded()
    job_id = await env.request(erun_id)

    async def crash(n: int, target: Any, *args: Any, **kwargs: Any) -> Any:
        await target(*args, **kwargs)
        raise Crash  # the points are written; nothing is recorded

    with pytest.raises(Crash):
        await env.indexer(ScriptedIndex(env.index, upsert=crash), worker_id="indexer-dead").run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "running"
    assert (await env.get(KnowledgeDocumentVersion, version_id)).status == "approved"
    await env.sql(
        "UPDATE ingestion_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :id", id=job_id
    )

    job = await env.run(job_id, env.indexer(worker_id="indexer-fresh"))
    assert (job.status, job.worker_id) == ("succeeded", "indexer-fresh")
    assert "lease expired; job taken over" in [e.message for e in await env.base.events(job_id)]
    run = await env.get(KnowledgeIndexingRun, uuid.UUID(job.result_summary["indexing_run_id"]))
    row = await env.collection(run)
    assert set(await env.points(row.name)) == await env.expected_ids(erun_id, row.space_key)  # no duplicates
    assert run.status == "verified"


async def test_a_cancelled_job_stops_before_recording_anything(env: Env) -> None:
    version_id, crun_id, erun_id = await env.embedded()
    job_id = await env.request(erun_id)

    async def cancel_after_first(n: int, target: Any, *args: Any, **kwargs: Any) -> Any:
        await target(*args, **kwargs)
        if n == 1:
            async with env.db.session_factory() as session:
                await indexing_service.change_job(session, env.actor, "indexing", job_id, "cancel")

    job = await env.run(job_id, env.indexer(ScriptedIndex(env.index, upsert=cancel_after_first)))
    assert job.status == "cancelled"
    (run,) = await env.chunks.rows(KnowledgeIndexingRun)
    assert run.status == "indexing" and run.verified_at is None
    assert all(
        c.qdrant_point_id is None for c in await env.chunks.rows(KnowledgeChunk, chunking_run_id=crun_id)
    )
    assert (await env.get(KnowledgeDocumentVersion, version_id)).status == "approved"
    async with env.db.session_factory() as session:
        run = await session.get(KnowledgeIndexingRun, run.id)
        assert await cleanup_refusal(session, run) is None  # partial points may be removed


async def test_transient_qdrant_errors_are_retried_inside_the_job(env: Env) -> None:
    _, _, erun_id = await env.embedded()

    async def flaky(n: int, target: Any, *args: Any, **kwargs: Any) -> Any:
        if n == 1:
            raise map_error(TimeoutError())
        return await target(*args, **kwargs)

    job = await env.run(await env.request(erun_id), env.indexer(ScriptedIndex(env.index, upsert=flaky)))
    assert job.status == "succeeded" and job.result_summary["retries"] == 1
    run = await env.get(KnowledgeIndexingRun, uuid.UUID(job.result_summary["indexing_run_id"]))
    assert run.retry_count == 1


async def test_persistent_timeouts_reschedule_the_job(env: Env) -> None:
    _, _, erun_id = await env.embedded()

    async def timeout(n: int, target: Any, *args: Any, **kwargs: Any) -> Any:
        raise map_error(TimeoutError())

    job = await env.run(await env.request(erun_id), env.indexer(ScriptedIndex(env.index, upsert=timeout)))
    assert (job.status, job.error_code, job.retry_count) == ("queued", "qdrant_timeout", 1)
    (run,) = await env.chunks.rows(KnowledgeIndexingRun)
    assert (run.status, run.last_error_code) == ("indexing", "qdrant_timeout")  # retried, not failed


async def test_an_unreachable_qdrant_reschedules_the_job(env: Env) -> None:
    _, _, erun_id = await env.embedded()
    settings = get_settings().model_copy(update={"QDRANT_URL": "http://127.0.0.1:1"})
    connection = QdrantConnection(settings)
    try:
        job = await env.run(await env.request(erun_id), env.indexer(QdrantVectorIndex(connection.client)))
    finally:
        await connection.close()
    assert (job.status, job.error_code, job.retry_count) == ("queued", "qdrant_unavailable", 1)
    assert await env.scalar("SELECT count(*) FROM knowledge_indexing_runs") == 0


async def test_invalid_qdrant_credentials_fail_permanently(env: Env) -> None:
    _, _, erun_id = await env.embedded()
    connection = QdrantConnection(
        get_settings().model_copy(update={"QDRANT_API_KEY": SecretStr("wrong-key")})
    )
    try:
        job = await env.run(await env.request(erun_id), env.indexer(QdrantVectorIndex(connection.client)))
    finally:
        await connection.close()
    assert (job.status, job.error_code, job.retry_count) == ("failed", "qdrant_unauthorized", 0)
    assert "wrong-key" not in (job.error_message or "")


@pytest.mark.parametrize(
    ("values", "fix_checksum", "code"),
    [
        ([float("nan")] + [0.0] * (DIMS - 1), True, "vector_not_finite"),
        ([3.0, 4.0] + [0.0] * (DIMS - 2), True, "vector_not_normalized"),
        ([1.0] + [0.0] * (DIMS - 1), False, "vector_checksum_mismatch"),
    ],
)
async def test_invalid_stored_vectors_are_refused_not_repaired(
    env: Env, values: list[float], fix_checksum: bool, code: str
) -> None:
    version_id, crun_id, erun_id = await env.embedded()
    await corrupt_vector(env, erun_id, values, fix_checksum=fix_checksum)
    job = await env.run(await env.request(erun_id))
    assert (job.status, job.error_code) == ("failed", code)
    (run,) = await env.chunks.rows(KnowledgeIndexingRun)
    assert run.status == "failed"
    assert "indexing.point_rejected" in await env.base.audit(version_id)
    assert (await env.get(KnowledgeDocumentVersion, version_id)).status == "approved"
    assert all(
        c.indexing_status == "pending" for c in await env.chunks.rows(KnowledgeChunk, chunking_run_id=crun_id)
    )


async def test_an_incompatible_existing_collection_is_never_recreated(env: Env) -> None:
    _, _, erun_id = await env.embedded()
    space_key = f"fake:fake-embedding-v1:{DIMS}:in1"
    name = collection_name(env.prefix, space_key, "fake-embedding-v1", DIMS)
    await env.client.create_collection(
        name, vectors_config=qm.VectorParams(size=8, distance=qm.Distance.COSINE)
    )
    await env.client.upsert(name, [qm.PointStruct(id=str(uuid.uuid4()), vector=[1.0] + [0.0] * 7)])
    job = await env.run(await env.request(erun_id))
    assert (job.status, job.error_code) == ("failed", "collection_incompatible")
    info = await env.client.get_collection(name)
    assert info.config.params.vectors.size == 8 and info.points_count == 1  # untouched


async def test_a_partial_upsert_fails_verification_and_a_retry_completes(env: Env) -> None:
    _, _, erun_id = await env.embedded()
    job_id = await env.request(erun_id)

    async def partial(n: int, target: Any, name: str, records: list[VectorRecord]) -> Any:
        return await target(name, records[: max(1, len(records) // 2)])

    job = await env.run(job_id, env.indexer(ScriptedIndex(env.index, upsert=partial)))
    assert (job.status, job.error_code) == ("queued", "verification_failed")
    await env.sql("UPDATE ingestion_jobs SET next_retry_at = now() WHERE id = :id", id=job_id)
    job = await env.run(job_id)
    assert job.status == "succeeded"
    run = await env.get(KnowledgeIndexingRun, uuid.UUID(job.result_summary["indexing_run_id"]))
    row = await env.collection(run)
    assert set(await env.points(row.name)) == await env.expected_ids(erun_id, row.space_key)


async def test_an_indexing_job_never_indexes_another_versions_vectors(env: Env) -> None:
    _, _, erun_a = await env.embedded()
    _, _, erun_b = await env.embedded()
    job_id = await env.request(erun_a)
    await env.sql(
        "UPDATE ingestion_jobs SET parameters = jsonb_build_object('embedding_run_id', CAST(:r AS text)) "
        "WHERE id = :id",
        r=str(erun_b),
        id=job_id,
    )
    job = await env.run(job_id)
    assert (job.status, job.error_code) == ("failed", "embedding_run_not_found")
    assert await env.scalar("SELECT count(*) FROM knowledge_indexing_runs") == 0


async def test_indexing_requests_are_checked(env: Env) -> None:
    _, _, erun_id = await env.embedded()
    with pytest.raises(PermissionDeniedError):
        await env.request(erun_id, await env.actor_with(READER))
    await env.request(erun_id, await env.actor_with(MANAGER))  # manage is enough to index
    with pytest.raises(ConflictError):  # one active indexing job per version
        await env.request(erun_id)


async def test_embed_and_index_flags_chain_the_whole_pipeline(env: Env) -> None:
    version_id, _ = await env.chunks.chunked(embed=True, index=True)
    (embedding_job,) = await env.chunks.rows(IngestionJob, job_type="embedding")
    assert embedding_job.parameters["index"] is True
    await env.chunks.embedder().run_once()
    (job,) = await env.chunks.rows(IngestionJob, job_type="indexing")
    assert job.status == "queued" and job.parameters["requested_by_job"] == str(embedding_job.id)
    assert job.requested_by_id == env.actor.id
    job = await env.run(job.id)
    assert job.status == "succeeded"
    assert (await env.get(KnowledgeDocumentVersion, version_id)).status == "indexed"


async def test_a_superseded_chunking_run_cannot_be_indexed(env: Env) -> None:
    version_id, _, erun_id = await env.embedded()
    job_id = await env.request(erun_id)
    await env.chunk_version(version_id, OTHER)
    job = await env.run(job_id)
    assert (job.status, job.error_code) == ("failed", "input_not_eligible")
    with pytest.raises(ConflictError):
        await env.request(erun_id)


# --- Supersession, cleanup and activation --------------------------------------------------------


async def test_rechunking_supersedes_the_old_run_and_cleanup_follows_verification(env: Env) -> None:
    version_id, old_crun, old_erun, old_run = await env.indexed()
    row = await env.collection(old_run)
    old_ids = await env.expected_ids(old_erun, row.space_key)

    new_crun = await env.chunk_version(version_id, OTHER)
    with pytest.raises(ConflictError):  # still serves the version until a replacement is verified
        await env.cleanup(old_run.id)
    new_erun = await env.embed(new_crun)
    job, new_run = await env.index_run(new_erun)
    assert job.result_summary["superseded_runs"] == [str(old_run.id)]
    old_run = await env.get(KnowledgeIndexingRun, old_run.id)
    assert (old_run.status, new_run.status) == ("superseded", "verified")
    new_ids = await env.expected_ids(new_erun, row.space_key)
    assert set(await env.points(row.name)) == old_ids | new_ids  # old points kept until cleanup

    with pytest.raises(PermissionDeniedError):  # deleting points needs knowledge.approve
        await env.cleanup(old_run.id, await env.actor_with(MANAGER))
    job = await env.cleanup(old_run.id)
    assert job.status == "succeeded" and job.result_summary["deleted"] == len(old_ids)
    assert set(await env.points(row.name)) == new_ids
    old_run = await env.get(KnowledgeIndexingRun, old_run.id)
    assert (old_run.status, old_run.deleted_count) == ("deleted", len(old_ids))
    assert old_run.details["status_before_cleanup"] == "superseded"
    old_chunks = [
        c for c in await env.chunks.rows(KnowledgeChunk, chunking_run_id=old_crun) if c.qdrant_point_id
    ]
    assert old_chunks and all(c.indexing_status == "deleted" for c in old_chunks)
    assert "indexing.points_deleted" in await env.base.audit(version_id)
    with pytest.raises(ConflictError):
        await env.cleanup(old_run.id)  # already deleted


async def test_activation_is_manual_and_requires_verified_indexing(env: Env) -> None:
    embedded_only, _, _ = await env.embedded()
    with pytest.raises(ConflictError):
        await env.activate(embedded_only)
    version_id, _, _, _ = await env.indexed()
    with pytest.raises(PermissionDeniedError):
        await env.activate(version_id, await env.actor_with(MANAGER))
    result = await env.activate(version_id)
    assert (result.version_status, result.current_version_id) == ("active", version_id)
    assert result.superseded_version_id is None


async def test_a_new_version_replaces_the_old_one_only_after_it_is_verified(env: Env) -> None:
    v1, _, _, run1 = await env.indexed()
    await env.activate(v1)
    document_id = (await env.get(KnowledgeDocumentVersion, v1)).document_id
    v2 = await env.new_version(document_id, DOC + b"\nA new closing paragraph for version two.\n")
    erun2 = await env.embed(await env.chunk_version(v2))
    with pytest.raises(ConflictError):  # v1 is still the active version
        await env.cleanup(run1.id)
    _, run2 = await env.index_run(erun2)
    assert run2.collection_id == run1.collection_id
    with pytest.raises(ConflictError):  # v2 indexed but not active yet: v1 still serves
        await env.cleanup(run1.id)
    result = await env.activate(v2)
    assert result.superseded_version_id == v1
    assert (await env.get(KnowledgeDocumentVersion, v1)).status == "superseded"
    row = await env.collection(run1)
    job = await env.cleanup(run1.id)
    assert job.status == "succeeded"
    assert set(await env.points(row.name)) == await env.expected_ids(erun2, row.space_key)


async def _retrieving_agent(env: Env, version_id: uuid.UUID) -> uuid.UUID:
    """An active version and an agent allowed to retrieve from its source (test data only)."""
    await env.activate(version_id)
    version = await env.get(KnowledgeDocumentVersion, version_id)
    document = await env.get(KnowledgeDocument, version.document_id)
    async with env.db.session_factory() as session:
        agent = await make_agent(session)
        await knowledge_service.set_agent_access(
            session, env.actor, agent.id, AccessLevel.RETRIEVE, source_id=document.source_id
        )
        await session.commit()
        return agent.id


async def _authorized(env: Env, agent_id: uuid.UUID, ids: list[uuid.UUID], **kwargs: Any) -> set[uuid.UUID]:
    async with env.db.session_factory() as session:
        return {c.id for c in await authorize_chunk_ids(session, agent_id, ids, **kwargs)}


async def _pointed(env: Env, crun_id: uuid.UUID) -> list[uuid.UUID]:
    return [c.id for c in await env.chunks.rows(KnowledgeChunk, chunking_run_id=crun_id) if c.qdrant_point_id]


async def test_retrieval_follows_the_verified_indexing_run_through_rechunking(env: Env) -> None:
    version_id, crun_id, _, old_run = await env.indexed()
    agent_id = await _retrieving_agent(env, version_id)
    old = await _pointed(env, crun_id)
    assert old and await _authorized(env, agent_id, old) == set(old)

    new_crun = await env.chunk_version(version_id, OTHER)
    every_new = [c.id for c in await env.chunks.rows(KnowledgeChunk, chunking_run_id=new_crun)]
    # Re-chunking alone changes nothing: the verified run keeps serving its chunks (Stage 3.8.2).
    assert await _authorized(env, agent_id, old) == set(old)
    assert await _authorized(env, agent_id, every_new) == set()
    new_erun = await env.embed(new_crun)
    assert await _authorized(env, agent_id, old) == set(old)  # embedded, not yet verified
    _, new_run = await env.index_run(new_erun)

    new = await _pointed(env, new_crun)
    assert await _authorized(env, agent_id, old) == set()  # PostgreSQL stays the boundary
    assert new and await _authorized(env, agent_id, new) == set(new)
    assert await _authorized(env, agent_id, new, collection_id=new_run.collection_id) == set(new)
    assert await _authorized(env, agent_id, new, collection_id=uuid.uuid4()) == set()
    assert new_run.collection_id == old_run.collection_id


async def test_a_failed_replacement_never_interrupts_the_verified_chunks(env: Env) -> None:
    version_id, crun_id, _, old_run = await env.indexed()
    agent_id = await _retrieving_agent(env, version_id)
    old = await _pointed(env, crun_id)
    new_erun = await env.embed(await env.chunk_version(version_id, OTHER))
    await corrupt_vector(env, new_erun, [float("nan")] * DIMS, fix_checksum=True)
    job = await env.run(await env.request(new_erun))
    assert job.status == "failed"
    assert (await env.get(KnowledgeIndexingRun, old_run.id)).status == "verified"
    assert await _authorized(env, agent_id, old) == set(old)  # still served
    with pytest.raises(ConflictError):  # and its points cannot be cleaned up
        await env.cleanup(old_run.id)


async def test_a_superseded_run_is_reindexed_when_its_configuration_is_chosen_again(env: Env) -> None:
    version_id, crun_id, erun_id, old_run = await env.indexed()
    row = await env.collection(old_run)
    agent_id = await _retrieving_agent(env, version_id)
    old = await _pointed(env, crun_id)
    other_erun = await env.embed(await env.chunk_version(version_id, OTHER))
    _, other_run = await env.index_run(other_erun)
    assert (await env.get(KnowledgeIndexingRun, old_run.id)).status == "superseded"
    points_before = set(await env.points(row.name))

    assert await env.chunk_version(version_id) == crun_id  # the original configuration again
    assert await env.embed(crun_id) == erun_id
    assert await _authorized(env, agent_id, old) == set()  # not served until verified again
    job, again = await env.index_run(erun_id)

    assert again.id == old_run.id and again.status == "verified" and again.superseded_at is None
    assert job.result_summary["reverified"] is True and job.result_summary["upserted"] == 0
    assert job.result_summary["superseded_runs"] == [str(other_run.id)]
    assert (await env.get(KnowledgeIndexingRun, other_run.id)).status == "superseded"
    assert set(await env.points(row.name)) == points_before  # points reused, nothing duplicated
    assert await _authorized(env, agent_id, old) == set(old)


async def test_a_run_whose_points_are_being_deleted_is_not_reindexed(env: Env) -> None:
    version_id, crun_id, erun_id, old_run = await env.indexed()
    _, _ = await env.index_run(await env.embed(await env.chunk_version(version_id, OTHER)))
    await env.sql(
        "UPDATE knowledge_indexing_runs SET status = 'deleting', superseded_at = NULL WHERE id = :id",
        id=old_run.id,
    )
    assert await env.chunk_version(version_id) == crun_id
    assert await env.embed(crun_id) == erun_id
    job = await env.run(await env.request(erun_id))
    assert (job.status, job.error_code) == ("failed", "indexing_run_busy")
    assert "cleanup" in job.error_message
    assert (await env.get(KnowledgeIndexingRun, old_run.id)).status == "deleting"


# --- Reconciliation ------------------------------------------------------------------------------


async def test_reconciliation_reports_then_repairs_then_deletes_only_with_approval(env: Env) -> None:
    _, _, erun_id, run = await env.indexed()
    row = await env.collection(run)
    expected = sorted(await env.expected_ids(erun_id, row.space_key))
    missing, mismatched, stranger = expected[0], expected[1], str(uuid.uuid4())
    await env.client.delete(row.name, qm.PointIdsList(points=[missing]), wait=True)
    await env.client.set_payload(row.name, {"vector_sha256": "0" * 64}, points=[mismatched], wait=True)
    await env.client.upsert(
        row.name, [qm.PointStruct(id=stranger, vector=[1.0] + [0.0] * (DIMS - 1), payload={})], wait=True
    )

    report = await env.reconcile(row.id)
    assert (report["missing"], report["mismatched"], report["unexpected"]) == (1, 1, 1)
    assert report["samples"]["unexpected"] == [stranger] and report["repaired"] == report["deleted"] == 0
    assert missing not in await env.points(row.name)  # report only: nothing changed

    report = await env.reconcile(row.id, repair=True)
    assert report["repaired"] == 2 and report["deleted"] == 0
    points = await env.points(row.name)
    assert missing in points and points[mismatched].payload["vector_sha256"] != "0" * 64
    assert stranger in points  # never deleted by a repair

    with pytest.raises(PermissionDeniedError):
        async with env.db.session_factory() as session:
            await indexing_service.request_reconcile(
                session, await env.actor_with(MANAGER), row.id, delete_unexpected=True
            )
    report = await env.reconcile(row.id, delete_unexpected=True)
    assert report["deleted"] == 1
    assert set(await env.points(row.name)) == set(expected)
    assert (await env.reconcile(row.id))["unexpected"] == 0
    refreshed = await env.get(KnowledgeVectorCollection, row.id)
    assert refreshed.last_reconciled_at is not None and refreshed.reconcile_summary["unexpected"] == 0


async def test_a_missing_collection_is_reported_and_recreated_by_repair(env: Env) -> None:
    _, _, erun_id, run = await env.indexed()
    row = await env.collection(run)
    await env.client.delete_collection(row.name)
    report = await env.reconcile(row.id)
    assert report["collection_missing"] is True and report["missing"] == run.point_count
    assert not await env.client.collection_exists(row.name)  # a report never creates anything
    report = await env.reconcile(row.id, repair=True)
    assert report["repaired"] == run.point_count
    assert set(await env.points(row.name)) == await env.expected_ids(erun_id, row.space_key)
    assert (
        await env.scalar(
            "SELECT count(*) FROM knowledge_audit_logs WHERE action = 'vector_collection.recreated_missing'"
        )
        == 1
    )


async def test_deletion_rechecks_live_runs_after_a_stale_comparison(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison is a snapshot: a run that started after it must never lose its points."""
    _, _, erun_id, run = await env.indexed()
    row = await env.collection(run)
    expected = await env.expected_ids(erun_id, row.space_key)
    stranger = str(uuid.uuid4())
    await env.client.upsert(
        row.name, [qm.PointStruct(id=stranger, vector=[1.0] + [0.0] * (DIMS - 1), payload={})], wait=True
    )

    async def before_the_run_existed(self: Any, session: Any, collection: Any) -> dict:
        return {}  # as if the comparison ran before the verified run was created

    monkeypatch.setattr(ReconcileWorker, "_expected", before_the_run_existed)
    report = await env.reconcile(row.id, delete_unexpected=True)
    assert report["unexpected"] == len(expected) + 1
    assert report["deleted"] == 1 and report["kept_live"] == len(expected)
    assert set(await env.points(row.name)) == expected


async def test_reconciliation_never_deletes_points_of_superseded_runs(env: Env) -> None:
    version_id, _, old_erun, old_run = await env.indexed()
    new_erun = await env.embed(await env.chunk_version(version_id, OTHER))
    await env.index_run(new_erun)
    row = await env.collection(old_run)
    report = await env.reconcile(row.id, delete_unexpected=True)
    assert report["superseded_points"] == old_run.point_count and report["deleted"] == 0
    assert await env.expected_ids(old_erun, row.space_key) <= set(await env.points(row.name))


# --- History -------------------------------------------------------------------------------------


async def test_indexing_history_cannot_be_deleted(env: Env) -> None:
    await env.indexed()
    for statement in ("DELETE FROM knowledge_indexing_runs", "DELETE FROM knowledge_vector_collections"):
        with pytest.raises(DBAPIError):
            await env.sql(statement)
