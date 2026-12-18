"""Vector store contract used by the RAG module.

The RAG module never imports qdrant-client directly. ``integrations/qdrant``
implements this protocol. Every search takes an explicit set of allowed
collections, so access filtering cannot be forgotten by a caller.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class VectorRecord:
    id: str
    vector: list[float]
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SearchHit:
    id: str
    score: float
    payload: dict[str, Any]


class VectorStore(Protocol):
    async def upsert(self, collection: str, records: list[VectorRecord]) -> None: ...

    async def search(
        self,
        *,
        allowed_collections: frozenset[str],
        query_vector: list[float],
        limit: int,
        filters: dict[str, Any] | None = None,
    ) -> list[SearchHit]: ...

    async def delete(self, collection: str, ids: list[str]) -> None: ...
