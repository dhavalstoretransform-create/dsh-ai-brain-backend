"""Stage 3.6 chunking and embedding workers against the local *_test database.

Real extraction (in-process) -> real chunking -> embedding with the deterministic fake provider
or scripted local providers. No network, no API keys, no Qdrant.
"""

import hashlib
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError
from app.database.session import Database
from app.integrations.llm import EmbeddingNotConfiguredError
from app.integrations.llm.base import EmbeddingProvider, EmbeddingProviderError, EmbeddingResult, InputType
from app.integrations.llm.fake import FakeEmbeddingProvider, fake_vector
from app.integrations.llm.huggingface_local import (
    HuggingFaceLocalEmbeddingProvider,
    LoadedModel,
    LocalModelOptions,
)
from app.integrations.storage.local import LocalFileStorage
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.chunking import service as chunking_service
from app.modules.chunking.chunker import embedding_input
from app.modules.chunking.config import ChunkingConfig
from app.modules.chunking.models import KnowledgeChunkingRun
from app.modules.chunking.tokenizer import HuggingFaceTokenizer, TokenizerUnavailable
from app.modules.chunking.worker import ChunkingWorker
from app.modules.embeddings import service as embedding_service
from app.modules.embeddings.generation import GenerationLimits
from app.modules.embeddings.models import KnowledgeChunkEmbedding, KnowledgeEmbeddingRun
from app.modules.embeddings.vectors import unpack
from app.modules.embeddings.worker import EmbeddingBudget, EmbeddingWorker
from app.modules.extraction.models import KnowledgeExtraction
from app.modules.ingestion.models import IngestionJob
from app.modules.knowledge.models import KnowledgeChunk, KnowledgeDocumentVersion
from tests.integration.kms_fixtures import READER, make_actor
from tests.integration.test_extraction_worker import ARCHIVE_DOCUMENT
from tests.integration.test_extraction_worker import Env as ExtractionEnv
from tests.unit.test_chunk_tokenizers import tiny as tiny_tokenizer
from tests.unit.test_huggingface_local import StandInModel

pytestmark = [pytest.mark.postgres, pytest.mark.anyio]


def sentence(i: int) -> str:
    return f"Sentence {i} explains one coaching practice for the reader."


def paragraph(start: int, count: int) -> str:
    return " ".join(sentence(i) for i in range(start, start + count))


DOC = (
    f"COACHING GUIDE\n\n{paragraph(0, 12)}\n\n{paragraph(12, 12)}\n\n"
    "Next Steps\n\nBook a session today with the coach.\n"
).encode()
CONFIG = ChunkingConfig(
    target_tokens=60,
    max_tokens=80,
    min_tokens=30,
    overlap_tokens=20,
    max_overlap_ratio=0.3,
    parent_max_tokens=400,
)
NO_PARENTS = CONFIG.model_copy(update={"parent_max_tokens": 0})
OTHER = CONFIG.model_copy(update={"target_tokens": 50})
FAST = GenerationLimits(backoff_base_seconds=0.001, backoff_max_seconds=0.01, max_attempts=2)
DIMS = 16


@dataclass
class Env:
    base: ExtractionEnv

    @property
    def db(self) -> Database:
        return self.base.db

    @property
    def actor(self) -> AuthenticatedUser:
        return self.base.actor

    def chunker(self, worker_id: str = "chunker-a", **kwargs: Any) -> ChunkingWorker:
        return ChunkingWorker(
            self.db.session_factory, LocalFileStorage(self.base.root), worker_id=worker_id, **kwargs
        )

    def embedder(
        self, provider: Callable[[], EmbeddingProvider] | None = None, **kwargs: Any
    ) -> EmbeddingWorker:
        options: dict[str, Any] = {"worker_id": "embedder-a", "limits": FAST} | kwargs
        factory = provider or (lambda: FakeEmbeddingProvider(dimensions=DIMS))
        return EmbeddingWorker(self.db.session_factory, factory, **options)

    async def extracted(self, data: bytes = DOC) -> tuple[uuid.UUID, uuid.UUID]:
        doc_id, version_id = await self.base.version(data, "txt")
        await self.base.request(doc_id, version_id)
        await self.base.worker().run_once()
        return doc_id, version_id

    async def request_chunking(
        self, doc_id: uuid.UUID, version_id: uuid.UUID, config: ChunkingConfig = CONFIG, **kwargs: Any
    ) -> uuid.UUID:
        async with self.db.session_factory() as session:
            job = await chunking_service.request_chunking(
                session, kwargs.pop("actor", self.actor), doc_id, version_id, config, **kwargs
            )
            return job.id

    async def chunked(self, config: ChunkingConfig = CONFIG, **kwargs: Any) -> tuple[uuid.UUID, uuid.UUID]:
        doc_id, version_id = await self.extracted()
        job_id = await self.request_chunking(doc_id, version_id, config, **kwargs)
        assert await self.chunker().run_once() == job_id
        job = await self.get(IngestionJob, job_id)
        assert job.status == "succeeded", job.error_code
        return version_id, uuid.UUID(job.result_summary["chunking_run_id"])

    async def request_embedding(self, run_id: uuid.UUID, **kwargs: Any) -> uuid.UUID:
        async with self.db.session_factory() as session:
            job = await embedding_service.request_embedding(
                session, kwargs.pop("actor", self.actor), run_id, provider_configured=True, **kwargs
            )
            return job.id

    async def get(self, model: Any, ident: uuid.UUID) -> Any:
        return await self.base.get(model, ident)

    async def rows(self, model: Any, **where: Any) -> list[Any]:
        async with self.db.session_factory() as session:
            statement = select(model)
            for key, value in where.items():
                statement = statement.where(getattr(model, key) == value)
            if hasattr(model, "chunk_index"):
                statement = statement.order_by(model.chunk_index)
            elif hasattr(model, "created_at"):
                statement = statement.order_by(model.created_at)
            return list(await session.scalars(statement))

    async def scalar(self, statement: str, **params: Any) -> Any:
        return await self.base.scalar(statement, **params)


@pytest.fixture
async def env(kms_db: Database, tmp_path: Path) -> Env:
    async with kms_db.session_factory() as session:
        actor = await make_actor(session)
        await session.commit()
    root = tmp_path / "storage"
    root.mkdir()
    return Env(ExtractionEnv(kms_db, root, actor))


# --- Chunking ------------------------------------------------------------------------------------


async def test_chunking_end_to_end_records_provenance_and_changes_nothing_else(env: Env) -> None:
    doc_id, version_id = await env.extracted()
    (extraction,) = await env.rows(KnowledgeExtraction, version_id=version_id)
    job_id = await env.request_chunking(doc_id, version_id)
    job = await env.get(IngestionJob, job_id)
    assert job.parameters["extraction_id"] == str(extraction.id)  # pinned at request time
    assert job.parameters["config_hash"] == CONFIG.config_hash

    assert await env.chunker().run_once() == job_id
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded" and job.lease_expires_at is None
    run = await env.get(KnowledgeChunkingRun, uuid.UUID(job.result_summary["chunking_run_id"]))
    assert (run.status, run.version_id, run.document_id, run.extraction_id, run.job_id) == (
        "current",
        version_id,
        doc_id,
        extraction.id,
        job_id,
    )
    assert (run.strategy, run.strategy_version, run.tokenizer) == (
        "structure_recursive",
        "1.0",
        "tiktoken/cl100k_base",
    )
    assert run.config == CONFIG.snapshot() and run.config_hash == CONFIG.config_hash
    assert run.offsets_reliable and run.superseded_at is None

    chunks = await env.rows(KnowledgeChunk, chunking_run_id=run.id)
    assert [c.chunk_index for c in chunks] == list(range(len(chunks))) == list(range(run.chunk_count))
    parents = [c for c in chunks if c.chunk_type == "section"]
    children = [c for c in chunks if c.chunk_type != "section"]
    assert len(parents) == run.parent_count == 1 and len(children) == run.embeddable_count >= 4
    assert run.total_tokens == sum(c.token_count for c in children)
    normalized = (env.base.root / extraction.normalized_text_key).read_text(encoding="utf-8")
    for chunk in chunks:
        assert chunk.content_hash == hashlib.sha256(chunk.content.encode()).hexdigest()
        assert chunk.document_id == doc_id and chunk.version_id == version_id
        assert normalized[chunk.char_start : chunk.char_end] == chunk.content
        assert chunk.indexing_status == "pending" and chunk.qdrant_point_id is None  # no Qdrant
        assert chunk.token_count <= (CONFIG.parent_max_tokens if chunk.chunk_type == "section" else 80)
    assert {c.parent_chunk_id for c in children if c.metadata_["heading_path"] == ["COACHING GUIDE"]} == {
        parents[0].id
    }
    assert any(c.metadata_["heading_path"] == ["Next Steps"] for c in children)

    version = await env.get(KnowledgeDocumentVersion, version_id)
    assert (version.status, version.approval_status) == ("approved", "approved")  # never advanced
    assert version.metadata_["scan_status"] == "not_scanned"
    assert "chunking.completed" in await env.base.audit(version_id)
    assert await env.scalar("SELECT count(*) FROM ingestion_jobs WHERE job_type = 'embedding'") == 0


async def test_identical_rechunking_reuses_the_run(env: Env) -> None:
    version_id, run_id = await env.chunked()
    doc_id = (await env.get(KnowledgeDocumentVersion, version_id)).document_id
    count = await env.scalar("SELECT count(*) FROM knowledge_chunks")
    job_id = await env.request_chunking(doc_id, version_id)
    await env.chunker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded" and job.result_summary == {
        "chunking_run_id": str(run_id),
        "reused": True,
        "chunk_count": job.result_summary["chunk_count"],
    }
    assert await env.scalar("SELECT count(*) FROM knowledge_chunks") == count
    assert await env.scalar("SELECT count(*) FROM knowledge_chunking_runs") == 1
    assert "chunking.reused" in await env.base.audit(version_id)


async def test_a_new_configuration_adds_a_run_and_keeps_history(env: Env) -> None:
    version_id, first_id = await env.chunked()
    doc_id = (await env.get(KnowledgeDocumentVersion, version_id)).document_id
    before = await env.scalar("SELECT count(*) FROM knowledge_chunks WHERE chunking_run_id = :r", r=first_id)

    await env.request_chunking(doc_id, version_id, OTHER)
    await env.chunker().run_once()
    runs = await env.rows(KnowledgeChunkingRun, version_id=version_id)
    assert [r.status for r in runs] == ["superseded", "current"]
    assert runs[0].id == first_id and runs[0].superseded_at is not None
    assert runs[1].config_hash == OTHER.config_hash != runs[0].config_hash
    assert (
        await env.scalar("SELECT count(*) FROM knowledge_chunks WHERE chunking_run_id = :r", r=first_id)
        == before
    )

    # Going back to the first configuration reactivates its run instead of re-chunking.
    job_id = await env.request_chunking(doc_id, version_id, CONFIG)
    await env.chunker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.result_summary["chunking_run_id"] == str(first_id) and job.result_summary["reused"]
    runs = {r.id: r for r in await env.rows(KnowledgeChunkingRun, version_id=version_id)}
    assert runs[first_id].status == "current" and runs[first_id].superseded_at is None
    assert [r.status for r in runs.values()].count("current") == 1


async def test_runs_and_chunks_cannot_be_rewritten_or_deleted(env: Env) -> None:
    _, run_id = await env.chunked()
    for statement in (
        "UPDATE knowledge_chunks SET content = 'changed' WHERE chunking_run_id = :r",
        "UPDATE knowledge_chunks SET metadata = '{}'::jsonb WHERE chunking_run_id = :r",
        "UPDATE knowledge_chunks SET chunking_run_id = gen_random_uuid() WHERE chunking_run_id = :r",
        "UPDATE knowledge_chunking_runs SET config_hash = repeat('0', 64) WHERE id = :r",
        "UPDATE knowledge_chunking_runs SET chunk_count = 0 WHERE id = :r",
        "DELETE FROM knowledge_chunking_runs WHERE id = :r",
    ):
        with pytest.raises(DBAPIError):
            await env.base.sql(statement, r=run_id)


async def test_tampered_extraction_output_fails_and_is_audited(env: Env) -> None:
    doc_id, version_id = await env.extracted()
    (extraction,) = await env.rows(KnowledgeExtraction, version_id=version_id)
    (env.base.root / extraction.normalized_text_key).write_text("tampered", encoding="utf-8")
    job_id = await env.request_chunking(doc_id, version_id)
    await env.chunker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "integrity_failed")
    assert await env.rows(KnowledgeChunkingRun) == []
    assert "chunking.integrity_failed" in await env.base.audit(version_id)


async def test_version_archived_after_queueing_fails_the_job(env: Env) -> None:
    doc_id, version_id = await env.extracted()
    job_id = await env.request_chunking(doc_id, version_id)
    await env.base.sql(ARCHIVE_DOCUMENT, id=doc_id)
    await env.chunker().run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "input_not_eligible")
    assert await env.rows(KnowledgeChunkingRun) == []


async def test_requests_are_checked_before_a_job_is_created(env: Env) -> None:
    doc_id, version_id = await env.base.version(DOC, "txt")
    with pytest.raises(ConflictError):  # no successful extraction yet
        await env.request_chunking(doc_id, version_id)
    other_doc, unapproved = await env.base.version(b"Draft text here.", "txt", approve=False)
    with pytest.raises(ConflictError):
        await env.request_chunking(other_doc, unapproved)
    await env.base.request(doc_id, version_id)
    await env.base.worker().run_once()
    with pytest.raises(NotFoundError):  # version of another document
        await env.request_chunking(other_doc, version_id)
    async with env.db.session_factory() as session:
        reader = await make_actor(session, READER)
        await session.commit()
    with pytest.raises(PermissionDeniedError):
        await env.request_chunking(doc_id, version_id, actor=reader)
    await env.request_chunking(doc_id, version_id)
    with pytest.raises(ConflictError):  # one active chunking job per version
        await env.request_chunking(doc_id, version_id)
    assert await env.scalar("SELECT count(*) FROM ingestion_jobs WHERE job_type = 'chunking'") == 1


async def test_a_cancelled_job_never_commits_its_chunks(env: Env) -> None:
    doc_id, version_id = await env.extracted()
    job_id = await env.request_chunking(doc_id, version_id)
    worker = env.chunker()
    assert await worker.claim() == job_id
    async with env.db.session_factory() as session:
        await chunking_service.change_job(session, env.actor, job_id, "cancel")
    await worker.run_job(job_id)
    job = await env.get(IngestionJob, job_id)
    assert job.status == "cancelled"
    assert await env.rows(KnowledgeChunkingRun) == []
    assert await env.scalar("SELECT count(*) FROM knowledge_chunks") == 0


async def test_a_worker_whose_lease_was_taken_over_cannot_commit(env: Env) -> None:
    doc_id, version_id = await env.extracted()
    job_id = await env.request_chunking(doc_id, version_id)
    stale = env.chunker("chunker-stale")
    assert await stale.claim() == job_id
    await env.base.sql(
        "UPDATE ingestion_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :id", id=job_id
    )
    fresh = env.chunker("chunker-fresh")
    assert await fresh.run_once() == job_id
    await stale.run_job(job_id)  # finishes its work but is fenced out
    assert len(await env.rows(KnowledgeChunkingRun)) == 1
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded" and job.worker_id == "chunker-fresh"


async def test_concurrent_chunkers_claim_a_job_once(env: Env) -> None:
    doc_id, version_id = await env.extracted()
    job_id = await env.request_chunking(doc_id, version_id)
    first, second = env.chunker("a"), env.chunker("b")
    assert {await first.claim(), await second.claim()} == {job_id, None}


async def test_chunks_of_one_version_never_reference_another(env: Env) -> None:
    version_a, run_a = await env.chunked()
    version_b, run_b = await env.chunked()
    assert version_a != version_b
    for version_id, run_id in ((version_a, run_a), (version_b, run_b)):
        chunks = await env.rows(KnowledgeChunk, chunking_run_id=run_id)
        assert {c.version_id for c in chunks} == {version_id}
    # The database refuses a chunk that names a run of another version.
    with pytest.raises(DBAPIError):
        await env.base.sql(
            "INSERT INTO knowledge_chunks (id, document_id, version_id, chunking_run_id, chunk_index, "
            "chunk_type, content, content_hash) SELECT gen_random_uuid(), document_id, id, :run, 999, "
            "'text', 'x', repeat('a', 64) FROM knowledge_document_versions WHERE id = :version",
            run=run_a,
            version=version_b,
        )


# --- Embedding -----------------------------------------------------------------------------------


async def test_embed_true_chains_an_embedding_job_and_vectors_are_stored(env: Env) -> None:
    version_id, run_id = await env.chunked(embed=True)
    (job,) = await env.rows(IngestionJob, job_type="embedding")
    assert job.status == "queued" and job.parameters["chunking_run_id"] == str(run_id)
    assert job.requested_by_id == env.actor.id

    provider = FakeEmbeddingProvider(dimensions=DIMS)
    assert await env.embedder(lambda: provider).run_once() == job.id
    job = await env.get(IngestionJob, job.id)
    assert job.status == "succeeded", job.error_code
    run = await env.get(KnowledgeEmbeddingRun, uuid.UUID(job.result_summary["embedding_run_id"]))
    assert (run.status, run.provider, run.model, run.dimensions, run.space_key) == (
        "current",
        "fake",
        "fake-embedding-v1",
        DIMS,
        f"fake:fake-embedding-v1:{DIMS}:in1",
    )
    children = [
        c for c in await env.rows(KnowledgeChunk, chunking_run_id=run_id) if c.chunk_type != "section"
    ]
    rows = await env.rows(KnowledgeChunkEmbedding, embedding_run_id=run.id)
    assert len(rows) == run.chunk_count == run.embedded_count == len(children)  # parents not embedded
    assert run.reused_count == 0 and run.request_count == 1 and run.failed_batch_count == 0
    assert run.input_tokens > 0 and run.estimated_cost is None  # no price configured
    by_chunk = {r.chunk_id: r for r in rows}
    for chunk in children:
        row = by_chunk[chunk.id]
        expected_input = embedding_input(chunk.metadata_["heading_path"], chunk.content)
        assert row.input_sha256 == hashlib.sha256(expected_input.encode()).hexdigest()
        assert row.vector_sha256 == hashlib.sha256(row.vector).hexdigest()
        assert unpack(row.vector, DIMS) == pytest.approx(fake_vector(expected_input, DIMS), abs=1e-6)
    assert sorted(provider.calls[0]) == sorted(
        embedding_input(c.metadata_["heading_path"], c.content) for c in children
    )
    version = await env.get(KnowledgeDocumentVersion, version_id)
    assert version.status == "approved"  # still not indexed or activated
    assert await env.scalar("SELECT count(*) FROM knowledge_chunks WHERE qdrant_point_id IS NOT NULL") == 0
    assert "embedding.completed" in await env.base.audit(version_id)


async def test_repeated_embedding_of_the_same_run_and_space_is_reused(env: Env) -> None:
    _, run_id = await env.chunked()
    await env.request_embedding(run_id)
    await env.embedder().run_once()
    provider = FakeEmbeddingProvider(dimensions=DIMS)
    job_id = await env.request_embedding(run_id)
    await env.embedder(lambda: provider).run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded" and job.result_summary["reused"] is True
    assert provider.calls == []
    assert await env.scalar("SELECT count(*) FROM knowledge_embedding_runs") == 1


async def test_identical_inputs_of_a_new_chunking_run_reuse_vectors(env: Env) -> None:
    version_id, run_id = await env.chunked()
    await env.request_embedding(run_id)
    await env.embedder().run_once()
    doc_id = (await env.get(KnowledgeDocumentVersion, version_id)).document_id
    await env.request_chunking(doc_id, version_id, NO_PARENTS)  # same children, no parent
    await env.chunker().run_once()
    new_run = next(
        r for r in await env.rows(KnowledgeChunkingRun, version_id=version_id) if r.status == "current"
    )
    assert new_run.id != run_id
    provider = FakeEmbeddingProvider(dimensions=DIMS)
    job_id = await env.request_embedding(new_run.id)
    await env.embedder(lambda: provider).run_once()
    job = await env.get(IngestionJob, job_id)
    run = await env.get(KnowledgeEmbeddingRun, uuid.UUID(job.result_summary["embedding_run_id"]))
    assert run.reused_count == run.chunk_count > 0 and run.embedded_count == 0
    assert provider.calls == [] and run.request_count == 0
    rows = await env.rows(KnowledgeChunkEmbedding, embedding_run_id=run.id)
    assert all(r.reused for r in rows) and all(r.chunking_run_id == new_run.id for r in rows)


async def test_a_different_model_gets_its_own_space_and_run(env: Env) -> None:
    _, run_id = await env.chunked()
    await env.request_embedding(run_id)
    await env.embedder().run_once()
    await env.request_embedding(run_id)
    await env.embedder(lambda: FakeEmbeddingProvider(model="fake-embedding-v2", dimensions=32)).run_once()
    runs = await env.rows(KnowledgeEmbeddingRun, chunking_run_id=run_id)
    assert {(r.space_key, r.dimensions, r.status) for r in runs} == {
        (f"fake:fake-embedding-v1:{DIMS}:in1", DIMS, "current"),
        ("fake:fake-embedding-v2:32:in1", 32, "current"),  # spaces never replace each other
    }
    v2 = next(r for r in runs if r.dimensions == 32)
    rows = await env.rows(KnowledgeChunkEmbedding, embedding_run_id=v2.id)
    assert rows and all(not r.reused and len(r.vector) == 32 * 4 for r in rows)  # never mixed


class BrokenProvider(FakeEmbeddingProvider):
    def __init__(self, outcome: Callable[[list[str]], Any]):
        super().__init__(dimensions=DIMS)
        self.outcome = outcome
        self.attempts = 0

    async def embed_documents(
        self, texts: list[str], *, input_type: InputType = "document"
    ) -> EmbeddingResult:
        self.attempts += 1
        result = self.outcome(texts)
        if isinstance(result, BaseException):
            raise result
        return EmbeddingResult(vectors=result, model="fake-embedding-v1")


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (lambda texts: [[math.nan] * DIMS for _ in texts], "vector_not_finite"),
        (lambda texts: [[0.1] * (DIMS - 1) for _ in texts], "vector_dimension_mismatch"),
        (lambda texts: [[0.1] * DIMS for _ in texts[1:]], "vector_count_mismatch"),
        (
            lambda texts: EmbeddingProviderError("authentication_failed", "no", retryable=False),
            "authentication_failed",
        ),
    ],
)
async def test_bad_provider_responses_store_nothing(env: Env, outcome: Callable[..., Any], code: str) -> None:
    _, run_id = await env.chunked()
    job_id = await env.request_embedding(run_id)
    provider = BrokenProvider(outcome)
    await env.embedder(lambda: provider).run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", code)
    assert provider.attempts == 1  # permanent: never retried
    assert await env.scalar("SELECT count(*) FROM knowledge_embedding_runs") == 0
    assert await env.scalar("SELECT count(*) FROM knowledge_chunk_embeddings") == 0


async def test_transient_provider_errors_are_retried_then_the_job_is_rescheduled(env: Env) -> None:
    _, run_id = await env.chunked()
    job_id = await env.request_embedding(run_id)
    provider = BrokenProvider(
        lambda texts: EmbeddingProviderError("rate_limited", "slow down", retryable=True)
    )
    await env.embedder(lambda: provider).run_once()
    assert provider.attempts == FAST.max_attempts  # retried inside the job
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code, job.retry_count) == ("queued", "rate_limited", 1)  # then rescheduled
    assert await env.scalar("SELECT count(*) FROM knowledge_chunk_embeddings") == 0


async def test_flaky_provider_succeeds_after_a_retry(env: Env) -> None:
    _, run_id = await env.chunked()
    job_id = await env.request_embedding(run_id)
    calls = {"n": 0}

    def flaky(texts: list[str]) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            return EmbeddingProviderError("server_error", "503", retryable=True)
        return [fake_vector(t, DIMS) for t in texts]

    await env.embedder(lambda: BrokenProvider(flaky)).run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded"
    run = await env.get(KnowledgeEmbeddingRun, uuid.UUID(job.result_summary["embedding_run_id"]))
    assert (run.request_count, run.retry_count) == (2, 1)


@pytest.mark.parametrize(
    ("budget", "code"),
    [
        (EmbeddingBudget(max_tokens_per_job=10), "token_budget_exceeded"),
        (EmbeddingBudget(max_cost_per_job=1.0), "cost_limit_without_price"),
        (EmbeddingBudget(max_cost_per_job=0.0000001, price_per_million_tokens=0.02), "cost_budget_exceeded"),
    ],
)
async def test_budgets_are_enforced_before_any_provider_call(
    env: Env, budget: EmbeddingBudget, code: str
) -> None:
    _, run_id = await env.chunked()
    job_id = await env.request_embedding(run_id)
    provider = FakeEmbeddingProvider(dimensions=DIMS)
    await env.embedder(lambda: provider, budget=budget).run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", code)
    assert provider.calls == []


async def test_cost_is_estimated_from_the_configured_price(env: Env) -> None:
    _, run_id = await env.chunked()
    job_id = await env.request_embedding(run_id)
    budget = EmbeddingBudget(price_per_million_tokens=0.02, max_cost_per_job=1.0)
    await env.embedder(budget=budget).run_once()
    job = await env.get(IngestionJob, job_id)
    run = await env.get(KnowledgeEmbeddingRun, uuid.UUID(job.result_summary["embedding_run_id"]))
    assert run.estimated_cost is not None and run.estimated_cost > 0
    assert float(run.price_per_million_tokens) == 0.02


async def test_unconfigured_provider_fails_the_job(env: Env) -> None:
    _, run_id = await env.chunked()
    job_id = await env.request_embedding(run_id)

    def missing() -> EmbeddingProvider:
        raise EmbeddingNotConfiguredError("EMBEDDING_PROVIDER is not set.")

    await env.embedder(missing).run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "embedding_not_configured")


async def test_a_superseded_chunking_run_is_never_embedded(env: Env) -> None:
    version_id, run_id = await env.chunked()
    job_id = await env.request_embedding(run_id)
    doc_id = (await env.get(KnowledgeDocumentVersion, version_id)).document_id
    await env.request_chunking(doc_id, version_id, OTHER)
    await env.chunker().run_once()
    await env.embedder().run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "chunking_run_superseded")
    with pytest.raises(ConflictError):
        await env.request_embedding(run_id)


async def test_embedding_requests_are_checked(env: Env) -> None:
    _, run_id = await env.chunked()
    async with env.db.session_factory() as session:
        reader = await make_actor(session, READER)
        await session.commit()
    with pytest.raises(PermissionDeniedError):
        await env.request_embedding(run_id, actor=reader)
    with pytest.raises(NotFoundError):
        await env.request_embedding(uuid.uuid4())
    async with env.db.session_factory() as session:
        with pytest.raises(ConflictError):
            await embedding_service.request_embedding(session, env.actor, run_id, provider_configured=False)
    await env.request_embedding(run_id)
    with pytest.raises(ConflictError):  # one active embedding job per version
        await env.request_embedding(run_id)


async def test_a_corrupted_chunk_is_refused_and_audited(env: Env) -> None:
    version_id, run_id = await env.chunked()
    job_id = await env.request_embedding(run_id)
    async with env.db.session_factory() as session, session.begin():
        # Simulate storage corruption behind the immutability trigger.
        await session.execute(text("ALTER TABLE knowledge_chunks DISABLE TRIGGER USER"))
        await session.execute(
            text("UPDATE knowledge_chunks SET content = content || ' tampered' WHERE chunking_run_id = :r"),
            {"r": run_id},
        )
        await session.execute(text("ALTER TABLE knowledge_chunks ENABLE TRIGGER USER"))
    provider = FakeEmbeddingProvider(dimensions=DIMS)
    await env.embedder(lambda: provider).run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "chunk_integrity_failed")
    assert provider.calls == []
    assert "embedding.chunk_integrity_failed" in await env.base.audit(version_id)


async def test_embedding_history_is_append_only(env: Env) -> None:
    _, run_id = await env.chunked()
    await env.request_embedding(run_id)
    await env.embedder().run_once()
    for statement in (
        "UPDATE knowledge_chunk_embeddings SET vector = vector",
        "DELETE FROM knowledge_chunk_embeddings",
        "UPDATE knowledge_embedding_runs SET model = 'other'",
        "DELETE FROM knowledge_embedding_runs",
    ):
        with pytest.raises(DBAPIError):
            await env.base.sql(statement)


# --- Local Hugging Face provider (stand-in model, no download) ----------------------------------


def local_provider(
    model: Any, loads: list[int], *, fail_first: bool = False
) -> HuggingFaceLocalEmbeddingProvider:
    def loader(options: LocalModelOptions) -> LoadedModel:
        loads.append(1)
        if fail_first and len(loads) == 1:
            raise EmbeddingProviderError("model_download_failed", "connection reset", retryable=True)
        return LoadedModel(model=model, revision=STAND_IN_REVISION, device="cpu", details={"threads": "2"})

    options = LocalModelOptions(model="BAAI/bge-m3", dimensions=DIMS, batch_size=4, max_seq_length=1024)
    return HuggingFaceLocalEmbeddingProvider(options, loader=loader)


STAND_IN_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"


async def test_the_local_model_adapter_through_the_worker(env: Env) -> None:
    version_id, run_id = await env.chunked()
    model, loads, built = StandInModel(dims=DIMS), [], []

    def factory() -> EmbeddingProvider:
        built.append(1)
        return local_provider(model, loads)

    worker = env.embedder(factory)
    job_id = await env.request_embedding(run_id)
    await worker.run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded", job.error_code
    run = await env.get(KnowledgeEmbeddingRun, uuid.UUID(job.result_summary["embedding_run_id"]))
    assert (run.provider, run.model, run.dimensions) == ("huggingface_local", "BAAI/bge-m3", DIMS)
    assert run.model_revision == STAND_IN_REVISION and run.normalization == "l2"
    assert run.tokenizer == f"huggingface/BAAI/bge-m3@{STAND_IN_REVISION}"
    assert run.space_key == f"huggingface_local:baai/bge-m3:{STAND_IN_REVISION[:12]}:{DIMS}:in1"
    assert run.usage["execution"] == "local" and run.usage["device"] == "cpu"
    assert run.usage["dtype"] == "float32" and run.usage["provider_ms"] >= 0
    rows = await env.rows(KnowledgeChunkEmbedding, embedding_run_id=run.id)
    children = [
        c for c in await env.rows(KnowledgeChunk, chunking_run_id=run_id) if c.chunk_type != "section"
    ]
    texts = [embedding_input(c.metadata_["heading_path"], c.content) for c in children]
    assert run.input_tokens == sum(len(t.split()) + 2 for t in texts)  # the model's tokenizer
    assert sorted(t for p in model.passes for t in p) == sorted(texts)
    assert all(len(p) <= 4 for p in model.passes)  # EMBEDDING_LOCAL_BATCH_SIZE
    for row in rows:
        values = unpack(row.vector, DIMS)
        assert math.isclose(math.fsum(v * v for v in values), 1.0, abs_tol=1e-5)

    # A second job in the same worker process reuses the loaded model.
    doc_id = (await env.get(KnowledgeDocumentVersion, version_id)).document_id
    await env.request_chunking(doc_id, version_id, NO_PARENTS)
    await env.chunker().run_once()
    new_run = next(
        r for r in await env.rows(KnowledgeChunkingRun, version_id=version_id) if r.status == "current"
    )
    await env.request_embedding(new_run.id)
    await worker.run_once()
    assert built == [1] and loads == [1]


async def test_a_failed_model_download_is_retried_by_a_later_attempt(env: Env) -> None:
    _, run_id = await env.chunked()
    loads: list[int] = []
    provider = local_provider(StandInModel(dims=DIMS), loads, fail_first=True)
    worker = env.embedder(lambda: provider)
    job_id = await env.request_embedding(run_id)
    await worker.run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code, job.retry_count) == ("queued", "model_download_failed", 1)
    await env.base.sql(
        "UPDATE ingestion_jobs SET next_retry_at = now() - interval '1 second' WHERE id = :id", id=job_id
    )
    await worker.run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded" and loads == [1, 1]


async def test_a_wrong_model_dimension_fails_permanently(env: Env) -> None:
    _, run_id = await env.chunked()
    provider = local_provider(StandInModel(dims=DIMS * 2), [])
    job_id = await env.request_embedding(run_id)
    await env.embedder(lambda: provider).run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "model_dimension_mismatch")
    assert await env.scalar("SELECT count(*) FROM knowledge_embedding_runs") == 0


async def test_chunks_are_sized_with_the_tokenizer_named_in_the_configuration(env: Env) -> None:
    doc_id, version_id = await env.extracted()
    hf_name = "huggingface/BAAI/bge-m3@abc123"
    config = CONFIG.model_copy(update={"tokenizer": hf_name})
    requested: list[str] = []

    def loader(name: str) -> Any:
        requested.append(name)
        return HuggingFaceTokenizer(name, tiny_tokenizer())

    job_id = await env.request_chunking(doc_id, version_id, config)
    await env.chunker(tokenizer_loader=loader).run_once()
    job = await env.get(IngestionJob, job_id)
    assert job.status == "succeeded", job.error_code
    run = await env.get(KnowledgeChunkingRun, uuid.UUID(job.result_summary["chunking_run_id"]))
    assert run.tokenizer == hf_name and run.config["tokenizer"] == hf_name and requested == [hf_name]
    assert run.config_hash == config.config_hash != CONFIG.config_hash


async def test_an_unavailable_tokenizer_fails_the_chunking_job(env: Env) -> None:
    doc_id, version_id = await env.extracted()
    config = CONFIG.model_copy(update={"tokenizer": "huggingface/BAAI/bge-m3"})

    def offline(name: str) -> Any:
        raise TokenizerUnavailable("not cached", retryable=False)

    job_id = await env.request_chunking(doc_id, version_id, config)
    await env.chunker(tokenizer_loader=offline).run_once()
    job = await env.get(IngestionJob, job_id)
    assert (job.status, job.error_code) == ("failed", "tokenizer_unavailable")
    assert await env.rows(KnowledgeChunkingRun) == []
