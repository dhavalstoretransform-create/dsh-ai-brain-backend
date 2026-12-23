"""Collection management (Stage 3.7): one Qdrant collection per embedding space.

Name: ``{QDRANT_COLLECTION_PREFIX}_{model slug}_{dimensions}_{sha256(space_key)[:12]}``, for
example ``dsh_kms_bge-m3_1024_3f9a0c51d2e7``. It is derived from the embedding space recorded
in PostgreSQL, validated, stored in ``knowledge_vector_collections`` the first time the space is
indexed, and from then on always read from there. Clients never supply collection names.

A space key contains the provider, model, revision, dimensions and input version, so a new
model, new weights or a new input format always get a new collection: vectors of different
spaces are never mixed. Each collection carries its configuration as Qdrant collection
metadata. An existing collection is used only if its dimensions, distance and metadata match;
otherwise indexing stops with ``collection_incompatible``. Collections are never recreated or
deleted automatically. A registered collection that has disappeared from Qdrant (lost volume)
is created again empty, with a warning, and reconciliation then reports its missing points.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.embeddings.models import KnowledgeEmbeddingRun
from app.modules.embeddings.vectors import NORMALIZATION, space_key_for
from app.modules.indexing.models import CollectionStatus, KnowledgeVectorCollection
from app.modules.indexing.points import KEYWORD_INDEXES, PAYLOAD_VERSION
from app.modules.vector_store.base import CollectionInfo, CollectionSpec, VectorIndex

CONFIG_VERSION = 1  # bump when the collection settings or metadata format change
DISTANCE = "cosine"
MANAGED_BY = "dsh-ai-brain"
_NAME = re.compile(r"^[a-z][a-z0-9_-]{2,99}$")
# Metadata keys that must match exactly for a collection to be reused.
_IDENTITY_KEYS = (
    "managed_by",
    "space_key",
    "provider",
    "model",
    "model_revision",
    "dimensions",
    "distance",
    "normalization",
    "input_version",
    "config_version",
)


class CollectionIncompatible(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code = code
        self.message = message


def collection_name(prefix: str, space_key: str, model: str, dimensions: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", model.rsplit("/", 1)[-1].lower()).strip("-")[:30] or "model"
    name = f"{prefix}_{slug}_{dimensions}_{sha256(space_key.encode()).hexdigest()[:12]}"
    if not _NAME.match(name):
        raise CollectionIncompatible("collection_name_invalid", "The derived collection name is not valid.")
    return name


def metadata_for(row: KnowledgeVectorCollection) -> dict[str, Any]:
    return {
        "managed_by": MANAGED_BY,
        "space_key": row.space_key,
        "provider": row.provider,
        "model": row.model,
        "model_revision": row.model_revision,
        "dimensions": row.dimensions,
        "distance": row.distance,
        "normalization": row.normalization,
        "input_version": row.input_version,
        "config_version": row.config_version,
        "payload_version": PAYLOAD_VERSION,
    }


def spec_for(row: KnowledgeVectorCollection) -> CollectionSpec:
    return CollectionSpec(
        name=row.name,
        dimensions=row.dimensions,
        distance="cosine",
        metadata=metadata_for(row),
        keyword_indexes=KEYWORD_INDEXES,
    )


def check_compatible(info: CollectionInfo, row: KnowledgeVectorCollection) -> None:
    """Raise ``CollectionIncompatible`` unless the live collection matches the registered space."""
    if info.dimensions != row.dimensions:
        raise CollectionIncompatible(
            "collection_incompatible",
            f"The collection has {info.dimensions} dimensions, the embedding space {row.dimensions}.",
        )
    if info.distance != row.distance:
        raise CollectionIncompatible(
            "collection_incompatible", "The collection uses another distance metric."
        )
    expected = metadata_for(row)
    if info.metadata.get("managed_by") != MANAGED_BY:
        raise CollectionIncompatible(
            "collection_incompatible", "The collection exists but was not created by this application."
        )
    differing = [key for key in _IDENTITY_KEYS if info.metadata.get(key) != expected[key]]
    if differing:
        raise CollectionIncompatible(
            "collection_incompatible", f"The collection metadata differs: {', '.join(differing)}."
        )


def check_run_matches(row: KnowledgeVectorCollection, run: KnowledgeEmbeddingRun) -> None:
    """A registered space must describe the embedding run exactly (defence in depth)."""
    pairs = (
        (row.space_key, run.space_key),
        (row.provider, run.provider),
        (row.model, run.model),
        (row.model_revision, run.model_revision),
        (row.dimensions, run.dimensions),
        (row.normalization, run.normalization),
        (row.input_version, run.input_version),
    )
    if any(a != b for a, b in pairs):
        raise CollectionIncompatible(
            "collection_incompatible", "The registered collection does not match the embedding run."
        )


async def get_or_register(
    session: AsyncSession, run: KnowledgeEmbeddingRun, prefix: str
) -> KnowledgeVectorCollection:
    """The space's collection row, created on first use. Commits the session."""
    row = await session.scalar(
        select(KnowledgeVectorCollection).where(KnowledgeVectorCollection.space_key == run.space_key)
    )
    if row is None:
        row = KnowledgeVectorCollection(
            name=collection_name(prefix, run.space_key, run.model, run.dimensions),
            space_key=run.space_key,
            provider=run.provider,
            model=run.model,
            model_revision=run.model_revision,
            dimensions=run.dimensions,
            distance=DISTANCE,
            normalization=run.normalization,
            input_version=run.input_version,
            config_version=CONFIG_VERSION,
            status=CollectionStatus.ACTIVE.value,
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError:  # registered concurrently by another worker
            await session.rollback()
            row = await session.scalar(
                select(KnowledgeVectorCollection).where(KnowledgeVectorCollection.space_key == run.space_key)
            )
            if row is None:  # pragma: no cover - the unique key just said otherwise
                raise
    check_run_matches(row, run)
    if row.status != CollectionStatus.ACTIVE:
        raise CollectionIncompatible("collection_retired", "The collection for this space is retired.")
    return row


async def serving_collection(
    session: AsyncSession,
    *,
    provider: str,
    model: str,
    revision: str | None,
    dimensions: int,
    input_version: str,
) -> KnowledgeVectorCollection | None:
    """The registered, active collection of the given embedding space, or ``None`` (Stage 3.8.4).

    Retrieval searches only this collection: the name comes from PostgreSQL, never from a client.
    The row must describe the space exactly (as ``check_run_matches`` does for indexing), use cosine
    distance and L2-normalised vectors; anything else is treated as no collection (fail closed).
    """
    key = space_key_for(provider, model, revision, dimensions, input_version)
    row = await session.scalar(
        select(KnowledgeVectorCollection).where(KnowledgeVectorCollection.space_key == key)
    )
    if row is None or row.status != CollectionStatus.ACTIVE:
        return None
    expected = (provider, model, revision, dimensions, DISTANCE, NORMALIZATION, input_version)
    actual = (
        row.provider,
        row.model,
        row.model_revision,
        row.dimensions,
        row.distance,
        row.normalization,
        row.input_version,
    )
    return row if actual == expected else None


@dataclass(frozen=True, slots=True)
class EnsureResult:
    created: bool
    recreated_missing: bool


async def ensure_in_index(index: VectorIndex, row: KnowledgeVectorCollection) -> EnsureResult:
    """Create the collection if it does not exist, otherwise verify it. Idempotent."""
    info = await index.get_collection(row.name)
    created = False
    if info is None:
        created = await index.create_collection(spec_for(row))
        info = await index.get_collection(row.name)
        if info is None:  # pragma: no cover - created or existed a moment ago
            raise CollectionIncompatible("collection_unavailable", "The collection could not be created.")
    check_compatible(info, row)
    await index.ensure_keyword_indexes(row.name, KEYWORD_INDEXES)
    return EnsureResult(created=created, recreated_missing=created and row.qdrant_verified_at is not None)


def now() -> datetime:
    return datetime.now(UTC)
