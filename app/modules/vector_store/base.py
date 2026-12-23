"""Vector store contracts. Business code depends on these, never on qdrant-client.

``integrations/qdrant`` implements them. ``VectorIndex`` covers collection management, point
writes, reads and deletion for the indexing pipeline and reconciliation (Stage 3.7), and
similarity search for retrieval (Stage 3.8.4). It knows nothing about documents or permissions.

Search takes one collection name, which the caller resolves from PostgreSQL
(``knowledge_vector_collections``), never from a client. Every hit must still be re-authorised
against PostgreSQL (``app.modules.knowledge.access.authorize_chunk_ids``): payload filters only
narrow a search, they are never a security boundary.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

Distance = Literal["cosine"]


class VectorStoreError(Exception):
    """A vector store operation failed. ``code`` is stable; ``retryable`` marks transient errors
    (unavailable, timeout, 5xx, 429); permanent ones (credentials, bad request) are not retried."""

    def __init__(self, code: str, message: str = "", *, retryable: bool = False, status: int | None = None):
        super().__init__(code)
        self.code = code
        self.message = message or code
        self.retryable = retryable
        self.status = status


@dataclass(frozen=True, slots=True)
class VectorRecord:
    id: str
    vector: list[float]
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StoredPoint:
    id: str
    payload: dict[str, Any]
    vector: list[float] | None = None


@dataclass(frozen=True, slots=True)
class CollectionSpec:
    """What a collection must look like. ``metadata`` is stored on the collection itself."""

    name: str
    dimensions: int
    distance: Distance
    metadata: Mapping[str, Any]
    keyword_indexes: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class CollectionInfo:
    name: str
    dimensions: int | None  # None: not a single unnamed dense vector (not ours)
    distance: str | None  # lower case, e.g. "cosine"
    metadata: Mapping[str, Any]
    points_count: int | None
    indexed_vectors_count: int | None
    status: str


@dataclass(frozen=True, slots=True)
class SearchHit:
    id: str
    score: float
    payload: dict[str, Any]


class VectorIndex(Protocol):
    async def health(self) -> None: ...

    async def get_collection(self, name: str) -> CollectionInfo | None: ...

    async def create_collection(self, spec: CollectionSpec) -> bool:
        """Create it; ``False`` if it already existed (the caller then checks compatibility)."""
        ...

    async def ensure_keyword_indexes(self, name: str, fields: Sequence[str]) -> None: ...

    async def upsert(self, name: str, records: Sequence[VectorRecord]) -> None:
        """Insert or overwrite, and wait until the write is applied."""
        ...

    async def retrieve(self, name: str, ids: Sequence[str], *, with_vectors: bool) -> list[StoredPoint]: ...

    async def delete(self, name: str, ids: Sequence[str]) -> None: ...

    async def scroll(
        self, name: str, *, limit: int, offset: str | None, payload_fields: Sequence[str]
    ) -> tuple[list[StoredPoint], str | None]: ...

    async def count(self, name: str) -> int: ...

    async def search(
        self,
        name: str,
        vector: Sequence[float],
        *,
        limit: int,
        any_of: Mapping[str, Sequence[str]] | None = None,
    ) -> list[SearchHit]:
        """The ``limit`` nearest points, best first, with payloads and without vectors.

        ``any_of`` (optional) narrows the search to points whose payload field matches one of the
        listed keyword values for at least one field. It is an optimisation only: every hit must
        still be authorised against PostgreSQL."""
        ...
