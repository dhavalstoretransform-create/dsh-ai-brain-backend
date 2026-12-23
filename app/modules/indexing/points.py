"""Qdrant point construction and vector validation (Stage 3.7). Pure functions, no I/O.

Point ID
    ``uuid5(POINT_NAMESPACE, f"{space_key}|{chunk_id}")``. The same chunk in the same embedding
    space always gets the same ID, so a retried or repeated upsert overwrites the point instead
    of adding a duplicate. A chunk embedded in two spaces gets two IDs (one per collection), and
    a re-chunked version gets new chunk IDs and therefore new points. ``POINT_NAMESPACE`` is a
    fixed constant: changing it would orphan every existing point.

Payload (``PAYLOAD_VERSION`` 1)
    Immutable provenance only: identifiers, chunk position, headings, pages, language and
    checksums. No chunk text, titles, sensitivity, status or anything else that changes over
    time: retrieval (Stage 3.8) reads text from PostgreSQL after re-authorising each hit, so
    stale payload values can never grant access.

Validation
    Before indexing, every vector is re-read from PostgreSQL and must match its SHA-256, have
    the expected dimensions, contain only finite float32 values and have unit length (the
    Stage 3.6 generator L2-normalises every vector). Nothing is repaired: a bad vector stops
    the job.
"""

import math
import struct
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

# Fixed for ever (see the module docstring). Generated once with uuid4.
POINT_NAMESPACE = uuid.UUID("6f1c7d0e-3b52-4d8e-9a61-2c4b8f0d9e17")
PAYLOAD_VERSION = 1
NORM_TOLERANCE = 1e-4  # float32 rounding of a unit vector stays far below this
VECTOR_TOLERANCE = 1e-5  # Qdrant re-normalises cosine vectors; stored values may differ slightly
MAX_HEADINGS = 10
MAX_HEADING_CHARS = 200
KEYWORD_INDEXES = ("source_id", "document_id", "version_id", "chunk_id", "embedding_run_id")
_FLOAT32_MAX = 3.4028234663852886e38


class VectorInvalid(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code = code
        self.message = message


def point_id(space_key: str, chunk_id: uuid.UUID) -> str:
    return str(uuid.uuid5(POINT_NAMESPACE, f"{space_key}|{chunk_id}"))


def validate_vector(data: bytes, *, dimensions: int, expected_sha256: str) -> list[float]:
    """Unpack packed little-endian float32 bytes after checking them; raise ``VectorInvalid``."""
    if len(data) != dimensions * 4:
        raise VectorInvalid("vector_dimension_mismatch", "The stored vector has the wrong length.")
    if sha256(data).hexdigest() != expected_sha256:
        raise VectorInvalid("vector_checksum_mismatch", "The stored vector does not match its checksum.")
    values = list(struct.unpack(f"<{dimensions}f", data))
    if not all(math.isfinite(v) and abs(v) <= _FLOAT32_MAX for v in values):
        raise VectorInvalid("vector_not_finite", "The stored vector contains NaN or infinity.")
    norm = math.sqrt(math.fsum(v * v for v in values))
    if abs(norm - 1.0) > NORM_TOLERANCE:
        raise VectorInvalid("vector_not_normalized", "The stored vector is not L2-normalised.")
    return values


@dataclass(frozen=True, slots=True)
class PointSource:
    """Everything a point is built from, read from PostgreSQL by the worker."""

    chunk_id: uuid.UUID
    chunk_index: int
    chunk_type: str
    content_hash: str
    heading_path: Sequence[str]
    page_start: int | None
    page_end: int | None
    input_sha256: str
    vector_sha256: str
    source_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    extraction_id: uuid.UUID
    chunking_run_id: uuid.UUID
    embedding_run_id: uuid.UUID
    space_key: str
    model: str
    model_revision: str | None
    language: str


def build_payload(src: PointSource) -> dict[str, Any]:
    headings = [str(h)[:MAX_HEADING_CHARS] for h in list(src.heading_path)[:MAX_HEADINGS]]
    return {
        "payload_version": PAYLOAD_VERSION,
        "source_id": str(src.source_id),
        "document_id": str(src.document_id),
        "version_id": str(src.version_id),
        "extraction_id": str(src.extraction_id),
        "chunk_id": str(src.chunk_id),
        "chunking_run_id": str(src.chunking_run_id),
        "embedding_run_id": str(src.embedding_run_id),
        "space_key": src.space_key,
        "chunk_index": src.chunk_index,
        "chunk_type": src.chunk_type,
        "heading_path": headings,
        "page_start": src.page_start,
        "page_end": src.page_end,
        "language": src.language,
        "content_sha256": src.content_hash,
        "input_sha256": src.input_sha256,
        "vector_sha256": src.vector_sha256,
        "model": src.model,
        "model_revision": src.model_revision,
    }


def point_matches(
    stored_payload: dict[str, Any] | None,
    stored_vector: Sequence[float] | None,
    expected_payload: dict[str, Any],
    expected_vector: Sequence[float] | None,
) -> bool:
    """A point read back from the index matches what was written (payload exactly, vector
    within ``VECTOR_TOLERANCE``; pass ``expected_vector=None`` to compare payloads only)."""
    if stored_payload != expected_payload:
        return False
    if expected_vector is None:
        return True
    if stored_vector is None or len(stored_vector) != len(expected_vector):
        return False
    return all(abs(a - b) <= VECTOR_TOLERANCE for a, b in zip(stored_vector, expected_vector, strict=True))
