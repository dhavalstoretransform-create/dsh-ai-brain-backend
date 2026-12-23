"""Qdrant implementation of ``VectorIndex`` (Stage 3.7).

Only this package imports qdrant-client. Every call is bounded by a timeout, and every failure
becomes a ``VectorStoreError`` with a stable code:

==========================  ==========  =================================================
code                        retryable   cause
==========================  ==========  =================================================
``qdrant_unauthorized``     no          401 / 403: wrong or missing API key
``qdrant_bad_request``      no          400 / 422: rejected request (e.g. wrong vector size)
``collection_not_found``    no          404 on a collection that should exist
``qdrant_conflict``         no          409
``qdrant_unavailable``      yes         connection refused / reset, 429, 5xx
``qdrant_timeout``          yes         no answer within the timeout
==========================  ==========  =================================================

Writes use ``wait=True``: Qdrant answers only after the write is applied, so a later read
sees it. Error messages never contain the API key, vectors or payload values.
"""

import asyncio
from collections.abc import Awaitable, Mapping, Sequence
from typing import Any, TypeVar

import httpx
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from app.modules.vector_store.base import (
    CollectionInfo,
    CollectionSpec,
    SearchHit,
    StoredPoint,
    VectorRecord,
    VectorStoreError,
)

T = TypeVar("T")
_DISTANCES = {"cosine": qm.Distance.COSINE}


def map_error(exc: BaseException) -> VectorStoreError:
    """Translate a qdrant-client / transport exception into a ``VectorStoreError``."""
    if isinstance(exc, VectorStoreError):
        return exc
    if isinstance(exc, UnexpectedResponse):
        status = exc.status_code
        if status in (401, 403):
            return VectorStoreError("qdrant_unauthorized", "Qdrant refused the credentials.", status=status)
        if status == 404:
            return VectorStoreError("collection_not_found", "The collection does not exist.", status=status)
        if status == 409:
            return VectorStoreError("qdrant_conflict", "Qdrant reported a conflict.", status=status)
        if status in (400, 422):
            return VectorStoreError("qdrant_bad_request", "Qdrant rejected the request.", status=status)
        return VectorStoreError(
            "qdrant_unavailable", f"Qdrant answered HTTP {status}.", retryable=True, status=status
        )
    source = exc.source if isinstance(exc, ResponseHandlingException) else exc
    if isinstance(source, TimeoutError | httpx.TimeoutException):
        return VectorStoreError("qdrant_timeout", "Qdrant did not answer in time.", retryable=True)
    if isinstance(source, httpx.TransportError | OSError | ResponseHandlingException):
        return VectorStoreError("qdrant_unavailable", "Qdrant is not reachable.", retryable=True)
    return VectorStoreError("qdrant_error", f"Unexpected Qdrant client error ({type(exc).__name__}).")


def _point_id(value: Any) -> str:
    return str(value)


class QdrantVectorIndex:
    """``VectorIndex`` over one ``AsyncQdrantClient`` (owned by a ``QdrantConnection``)."""

    def __init__(self, client: AsyncQdrantClient, *, timeout_seconds: int = 30):
        self._client = client
        self._timeout = timeout_seconds

    async def _call(self, work: Awaitable[T]) -> T:
        try:
            return await asyncio.wait_for(work, timeout=self._timeout + 5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every client failure is translated
            raise map_error(exc) from None

    async def health(self) -> None:
        await self._call(self._client.get_collections())

    async def get_collection(self, name: str) -> CollectionInfo | None:
        if not await self._call(self._client.collection_exists(name)):
            return None
        try:
            info = await self._call(self._client.get_collection(name))
        except VectorStoreError as exc:
            if exc.code == "collection_not_found":
                return None
            raise
        params = info.config.params.vectors
        dimensions = distance = None
        if isinstance(params, qm.VectorParams):  # a single unnamed dense vector
            dimensions = params.size
            distance = str(params.distance.value).lower()
        return CollectionInfo(
            name=name,
            dimensions=dimensions,
            distance=distance,
            metadata=dict(getattr(info.config, "metadata", None) or {}),
            points_count=info.points_count,
            indexed_vectors_count=info.indexed_vectors_count,
            status=str(getattr(info.status, "value", info.status)),
        )

    async def create_collection(self, spec: CollectionSpec) -> bool:
        try:
            await self._call(
                self._client.create_collection(
                    spec.name,
                    vectors_config=qm.VectorParams(size=spec.dimensions, distance=_DISTANCES[spec.distance]),
                    metadata=dict(spec.metadata),
                    timeout=self._timeout,
                )
            )
        except VectorStoreError as exc:
            if exc.code == "qdrant_conflict":
                return False  # created concurrently or earlier: the caller verifies it
            raise
        return True

    async def ensure_keyword_indexes(self, name: str, fields: Sequence[str]) -> None:
        for field_name in fields:  # idempotent: re-creating an existing index is accepted
            await self._call(
                self._client.create_payload_index(
                    name, field_name, field_schema=qm.PayloadSchemaType.KEYWORD, wait=True
                )
            )

    async def upsert(self, name: str, records: Sequence[VectorRecord]) -> None:
        if not records:
            return
        points = [qm.PointStruct(id=r.id, vector=list(r.vector), payload=dict(r.payload)) for r in records]
        await self._call(self._client.upsert(name, points=points, wait=True, timeout=self._timeout))

    async def retrieve(self, name: str, ids: Sequence[str], *, with_vectors: bool) -> list[StoredPoint]:
        if not ids:
            return []
        rows = await self._call(
            self._client.retrieve(
                name, ids=list(ids), with_payload=True, with_vectors=with_vectors, timeout=self._timeout
            )
        )
        points: list[StoredPoint] = []
        for row in rows:
            vector = row.vector if isinstance(row.vector, list) else None
            points.append(
                StoredPoint(
                    id=_point_id(row.id),
                    payload=dict(row.payload or {}),
                    vector=[float(v) for v in vector] if vector is not None else None,  # type: ignore[union-attr]
                )
            )
        return points

    async def delete(self, name: str, ids: Sequence[str]) -> None:
        if not ids:
            return
        await self._call(
            self._client.delete(
                name, points_selector=qm.PointIdsList(points=list(ids)), wait=True, timeout=self._timeout
            )
        )

    async def scroll(
        self, name: str, *, limit: int, offset: str | None, payload_fields: Sequence[str]
    ) -> tuple[list[StoredPoint], str | None]:
        rows, next_offset = await self._call(
            self._client.scroll(
                name,
                limit=limit,
                offset=offset,
                with_payload=list(payload_fields) if payload_fields else False,
                with_vectors=False,
                timeout=self._timeout,
            )
        )
        points = [StoredPoint(id=_point_id(r.id), payload=dict(r.payload or {})) for r in rows]
        return points, (_point_id(next_offset) if next_offset is not None else None)

    async def count(self, name: str) -> int:
        result = await self._call(self._client.count(name, exact=True, timeout=self._timeout))
        return int(result.count)

    async def search(
        self,
        name: str,
        vector: Sequence[float],
        *,
        limit: int,
        any_of: Mapping[str, Sequence[str]] | None = None,
    ) -> list[SearchHit]:
        conditions = [
            qm.FieldCondition(key=key, match=qm.MatchAny(any=list(values)))
            for key, values in (any_of or {}).items()
            if values
        ]
        result = await self._call(
            self._client.query_points(
                name,
                query=list(vector),
                limit=limit,
                query_filter=qm.Filter(should=conditions) if conditions else None,
                with_payload=True,
                with_vectors=False,
                timeout=self._timeout,
            )
        )
        return [
            SearchHit(id=_point_id(p.id), score=float(p.score), payload=dict(p.payload or {}))
            for p in result.points
        ]
