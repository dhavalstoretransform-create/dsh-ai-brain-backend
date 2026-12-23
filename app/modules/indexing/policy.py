"""Indexing rules shared by the API and the workers (Stage 3.7).

Indexable
    Only the *current* embedding run of the *current* chunking run of an eligible version
    (source not rejected/archived, document not archived, version approved and not superseded,
    rejected or archived: the Stage 3.5 rule) can be indexed.

Cleanup (supersession policy)
    Points are never deleted while they may still be needed, and never before their
    replacement is verified:

    * ``failed`` runs, and ``indexing`` runs whose job has ended, can be cleaned up (partial points);
    * ``superseded`` runs can be: a newer verified run of the same version and collection exists;
    * a ``verified`` run of a version that was superseded by activation can be, only once the
      document's current version has a verified run in the same collection;
    * a ``verified`` run of an archived or rejected version, or of an archived document, can be;
    * anything else (the run serving the version's current chunks) is refused.

    PostgreSQL already hides superseded content from retrieval (``knowledge.access``), so keeping
    old points until an explicit cleanup is safe; cleanup only reclaims space.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError
from app.modules.chunking import service as chunking
from app.modules.chunking.models import KnowledgeChunkingRun, RunStatus
from app.modules.embeddings.models import KnowledgeEmbeddingRun
from app.modules.extraction.service import check_version_eligible
from app.modules.indexing.models import IndexingRunStatus, KnowledgeIndexingRun
from app.modules.ingestion.models import ACTIVE_JOB_STATUSES, IngestionJob
from app.modules.knowledge.constants import DocumentStatus, VersionStatus
from app.modules.knowledge.models import KnowledgeDocument, KnowledgeDocumentVersion


async def check_indexable(
    session: AsyncSession, embedding_run: KnowledgeEmbeddingRun, chunking_run: KnowledgeChunkingRun
) -> None:
    """Raise ``ConflictError`` unless the embedding run may be indexed now."""
    source, document, version = await chunking.load_version(
        session, chunking_run.document_id, chunking_run.version_id
    )
    check_version_eligible(source, document, version)
    if chunking_run.status != RunStatus.CURRENT:
        raise ConflictError("A newer chunking run replaced this one.")
    if embedding_run.status != RunStatus.CURRENT:
        raise ConflictError("A newer embedding run replaced this one.")


async def has_verified_run(session: AsyncSession, version_id: object, collection_id: object) -> bool:
    found = await session.scalar(
        select(KnowledgeIndexingRun.id).where(
            KnowledgeIndexingRun.version_id == version_id,
            KnowledgeIndexingRun.collection_id == collection_id,
            KnowledgeIndexingRun.status == IndexingRunStatus.VERIFIED.value,
        )
    )
    return found is not None


async def cleanup_refusal(session: AsyncSession, run: KnowledgeIndexingRun) -> str | None:
    """``None`` if the run's points may be deleted now, otherwise the reason it may not."""
    status = IndexingRunStatus(run.status)
    if status is IndexingRunStatus.DELETED:
        return "The points of this run were already deleted."
    if status in (IndexingRunStatus.DELETING, IndexingRunStatus.FAILED, IndexingRunStatus.SUPERSEDED):
        return None
    if status is IndexingRunStatus.INDEXING:
        job_status = await session.scalar(select(IngestionJob.status).where(IngestionJob.id == run.job_id))
        if job_status in {s.value for s in ACTIVE_JOB_STATUSES}:
            return "Indexing is still in progress."
        return None
    version = await session.get(KnowledgeDocumentVersion, run.version_id)
    document = await session.get(KnowledgeDocument, version.document_id) if version else None
    if version is None or document is None:  # pragma: no cover - FKs
        return "The document version no longer exists."
    if document.status == DocumentStatus.ARCHIVED or version.status in (
        VersionStatus.ARCHIVED,
        VersionStatus.REJECTED,
    ):
        return None
    if version.status == VersionStatus.SUPERSEDED:
        current = document.current_version_id
        if current is None or not await has_verified_run(session, current, run.collection_id):
            return "The document's current version is not indexed in this collection yet."
        return None
    return "This run serves the version's current chunks."
