"""Stage 3.7 pure logic: point IDs, vector validation, payloads, collection names and
compatibility, Qdrant error mapping, Qdrant endpoint settings. No database, no Qdrant."""

import math
import struct
import uuid
from hashlib import sha256
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from app.core.config import Settings
from app.integrations.qdrant.index import map_error
from app.modules.indexing.collections import (
    CONFIG_VERSION,
    CollectionIncompatible,
    check_compatible,
    collection_name,
    metadata_for,
)
from app.modules.indexing.models import INDEXING_RUN_TRANSITIONS, IndexingRunStatus, KnowledgeVectorCollection
from app.modules.indexing.points import (
    MAX_HEADINGS,
    PAYLOAD_VERSION,
    PointSource,
    VectorInvalid,
    build_payload,
    point_id,
    point_matches,
    validate_vector,
)
from app.modules.vector_store.base import CollectionInfo

SPACE = "huggingface_local:baai/bge-m3:5617a9f61b02:1024:in1"


def packed(values: list[float]) -> tuple[bytes, str]:
    data = struct.pack(f"<{len(values)}f", *values)
    return data, sha256(data).hexdigest()


def unit(n: int) -> list[float]:
    return [1 / math.sqrt(n)] * n


# --- Point IDs ------------------------------------------------------------------------------------


def test_point_ids_are_deterministic_uuids_per_space_and_chunk() -> None:
    chunk = uuid.uuid4()
    first = point_id(SPACE, chunk)
    assert first == point_id(SPACE, chunk)  # retries overwrite the same point
    assert uuid.UUID(first).version == 5
    assert first != point_id(SPACE, uuid.uuid4())  # another chunk
    assert first != point_id("fake:fake-embedding-v1:256:in1", chunk)  # another space


def test_point_id_namespace_is_fixed() -> None:
    # Changing the namespace would orphan every existing point: pin one known value.
    chunk = uuid.UUID("00000000-0000-0000-0000-000000000001")
    assert point_id("fake:m:16:in1", chunk) == str(
        uuid.uuid5(uuid.UUID("6f1c7d0e-3b52-4d8e-9a61-2c4b8f0d9e17"), f"fake:m:16:in1|{chunk}")
    )


# --- Vector validation ----------------------------------------------------------------------------


def test_valid_vector_is_unpacked() -> None:
    data, digest = packed(unit(16))
    values = validate_vector(data, dimensions=16, expected_sha256=digest)
    assert len(values) == 16 and math.isclose(math.fsum(v * v for v in values), 1.0, rel_tol=1e-6)


@pytest.mark.parametrize(
    ("values", "dimensions", "tamper", "code"),
    [
        (unit(16), 8, False, "vector_dimension_mismatch"),
        (unit(16), 16, True, "vector_checksum_mismatch"),
        ([math.nan, *unit(15)], 16, False, "vector_not_finite"),
        ([math.inf, *unit(15)], 16, False, "vector_not_finite"),
        ([0.5] * 16, 16, False, "vector_not_normalized"),
        ([0.0] * 16, 16, False, "vector_not_normalized"),
    ],
)
def test_invalid_vectors_are_rejected_not_repaired(
    values: list[float], dimensions: int, tamper: bool, code: str
) -> None:
    data, digest = packed(values)
    if tamper:
        digest = sha256(b"other").hexdigest()
    with pytest.raises(VectorInvalid) as raised:
        validate_vector(data, dimensions=dimensions, expected_sha256=digest)
    assert raised.value.code == code


# --- Payload --------------------------------------------------------------------------------------


def source(**overrides: Any) -> PointSource:
    values: dict[str, Any] = {
        "chunk_id": uuid.uuid4(),
        "chunk_index": 3,
        "chunk_type": "text",
        "content_hash": "a" * 64,
        "heading_path": ["Guide", "Pricing"],
        "page_start": 2,
        "page_end": 3,
        "input_sha256": "b" * 64,
        "vector_sha256": "c" * 64,
        "source_id": uuid.uuid4(),
        "document_id": uuid.uuid4(),
        "version_id": uuid.uuid4(),
        "extraction_id": uuid.uuid4(),
        "chunking_run_id": uuid.uuid4(),
        "embedding_run_id": uuid.uuid4(),
        "space_key": SPACE,
        "model": "BAAI/bge-m3",
        "model_revision": "5617a9f61b028005a4858fdac845db406aefb181",
        "language": "en",
    }
    return PointSource(**(values | overrides))


def test_payload_holds_provenance_and_no_text() -> None:
    src = source()
    payload = build_payload(src)
    assert payload["payload_version"] == PAYLOAD_VERSION == 1
    assert payload["chunk_id"] == str(src.chunk_id) and payload["version_id"] == str(src.version_id)
    assert payload["heading_path"] == ["Guide", "Pricing"] and payload["page_start"] == 2
    assert payload["content_sha256"] == "a" * 64 and payload["vector_sha256"] == "c" * 64
    for forbidden in ("content", "text", "title", "sensitivity_level", "status"):
        assert forbidden not in payload
    assert all(isinstance(v, str | int | list | type(None)) for v in payload.values())  # JSON-safe


def test_payload_caps_heading_count_and_length() -> None:
    payload = build_payload(source(heading_path=["x" * 500] * 30))
    assert len(payload["heading_path"]) == MAX_HEADINGS
    assert all(len(h) == 200 for h in payload["heading_path"])


def test_point_matching_compares_payload_exactly_and_vectors_with_tolerance() -> None:
    payload = build_payload(source())
    vector = unit(16)
    assert point_matches(dict(payload), [v + 1e-7 for v in vector], payload, vector)
    assert not point_matches(dict(payload), [v + 1e-3 for v in vector], payload, vector)
    assert not point_matches(payload | {"chunk_index": 4}, vector, payload, vector)
    assert not point_matches(payload, None, payload, vector)
    assert point_matches(payload, None, payload, None)  # payload-only comparison


# --- Collections ----------------------------------------------------------------------------------


def row(**overrides: Any) -> KnowledgeVectorCollection:
    values: dict[str, Any] = {
        "name": collection_name("dsh_kms", SPACE, "BAAI/bge-m3", 1024),
        "space_key": SPACE,
        "provider": "huggingface_local",
        "model": "BAAI/bge-m3",
        "model_revision": "5617a9f61b028005a4858fdac845db406aefb181",
        "dimensions": 1024,
        "distance": "cosine",
        "normalization": "l2",
        "input_version": "1",
        "config_version": CONFIG_VERSION,
    }
    return KnowledgeVectorCollection(**(values | overrides))


def test_collection_names_are_deterministic_and_validated() -> None:
    name = collection_name("dsh_kms", SPACE, "BAAI/bge-m3", 1024)
    assert name == collection_name("dsh_kms", SPACE, "BAAI/bge-m3", 1024)
    assert name.startswith("dsh_kms_bge-m3_1024_") and len(name.rsplit("_", 1)[1]) == 12
    assert name != collection_name(
        "dsh_kms", SPACE.replace("5617a9f61b02", "000000000000"), "BAAI/bge-m3", 1024
    )
    assert collection_name("dsh_kms", "x:y:16:in1", "Weird Model!!", 16).startswith("dsh_kms_weird-model_16_")
    with pytest.raises(CollectionIncompatible):
        collection_name("Bad Prefix", SPACE, "m", 16)


def info(**overrides: Any) -> CollectionInfo:
    values: dict[str, Any] = {
        "name": "c",
        "dimensions": 1024,
        "distance": "cosine",
        "metadata": metadata_for(row()),
        "points_count": 0,
        "indexed_vectors_count": 0,
        "status": "green",
    }
    return CollectionInfo(**(values | overrides))


def test_compatible_collection_passes() -> None:
    check_compatible(info(), row())


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"dimensions": 768}, "768 dimensions"),
        ({"distance": "dot"}, "distance"),
        ({"metadata": {}}, "not created by this application"),
        ({"metadata": metadata_for(row()) | {"model_revision": "other"}}, "model_revision"),
        ({"metadata": metadata_for(row()) | {"config_version": 99}}, "config_version"),
    ],
)
def test_incompatible_collections_are_rejected(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(CollectionIncompatible) as raised:
        check_compatible(info(**overrides), row())
    assert raised.value.code == "collection_incompatible" and message in raised.value.message


def test_run_status_transitions_never_skip_verification_or_resurrect_without_reindexing() -> None:
    assert IndexingRunStatus.VERIFIED in INDEXING_RUN_TRANSITIONS[IndexingRunStatus.INDEXING]
    assert (
        IndexingRunStatus.DELETED not in INDEXING_RUN_TRANSITIONS[IndexingRunStatus.VERIFIED]
    )  # via deleting
    assert INDEXING_RUN_TRANSITIONS[IndexingRunStatus.DELETING] == {IndexingRunStatus.DELETED}
    assert INDEXING_RUN_TRANSITIONS[IndexingRunStatus.DELETED] == {IndexingRunStatus.INDEXING}
    # A superseded run whose chunking configuration is chosen again is re-indexed (re-verified).
    assert INDEXING_RUN_TRANSITIONS[IndexingRunStatus.SUPERSEDED] == {
        IndexingRunStatus.DELETING,
        IndexingRunStatus.INDEXING,
    }
    assert IndexingRunStatus.VERIFIED not in INDEXING_RUN_TRANSITIONS[IndexingRunStatus.SUPERSEDED]


# --- Qdrant error mapping -------------------------------------------------------------------------


def unexpected(status: int) -> UnexpectedResponse:
    return UnexpectedResponse(status_code=status, reason_phrase="x", content=b"{}", headers=httpx.Headers())


@pytest.mark.parametrize(
    ("exc", "code", "retryable"),
    [
        (unexpected(401), "qdrant_unauthorized", False),
        (unexpected(403), "qdrant_unauthorized", False),
        (unexpected(404), "collection_not_found", False),
        (unexpected(400), "qdrant_bad_request", False),
        (unexpected(409), "qdrant_conflict", False),
        (unexpected(429), "qdrant_unavailable", True),
        (unexpected(503), "qdrant_unavailable", True),
        (ResponseHandlingException(httpx.ConnectError("refused")), "qdrant_unavailable", True),
        (ResponseHandlingException(httpx.ReadTimeout("slow")), "qdrant_timeout", True),
        (TimeoutError(), "qdrant_timeout", True),
        (ValueError("odd"), "qdrant_error", False),
    ],
)
def test_qdrant_errors_map_to_stable_codes(exc: BaseException, code: str, retryable: bool) -> None:
    error = map_error(exc)
    assert (error.code, error.retryable) == (code, retryable)


def test_error_messages_never_echo_the_api_key() -> None:
    error = map_error(ResponseHandlingException(httpx.ConnectError("api-key=supersecret refused")))
    assert "supersecret" not in error.message


# --- Settings: trusted Qdrant endpoints ----------------------------------------------------------

BASE = {
    "SECRET_KEY": "x" * 48,
    "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/db",
    "QDRANT_URL": "http://localhost:6333",
    "QDRANT_API_KEY": "",  # not inherited from the test environment
}


def make(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **(BASE | overrides))  # type: ignore[call-arg]


def test_loopback_http_qdrant_is_accepted_without_key() -> None:
    assert make(QDRANT_URL="http://127.0.0.1:6333").QDRANT_URL == "http://127.0.0.1:6333"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"QDRANT_URL": "http://qdrant.example.com:6333", "QDRANT_API_KEY": "k"}, "must use https"),
        ({"QDRANT_URL": "https://qdrant.example.com"}, "QDRANT_API_KEY is required"),
        ({"QDRANT_URL": "http://qdrant:6333"}, "QDRANT_API_KEY is required"),
    ],
)
def test_untrusted_qdrant_endpoints_are_refused(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make(**overrides)


def test_private_service_name_over_http_is_development_only() -> None:
    assert make(QDRANT_URL="http://qdrant:6333", QDRANT_API_KEY="k").QDRANT_URL == "http://qdrant:6333"
    assert make(QDRANT_URL="https://q.example.com", QDRANT_API_KEY="k").QDRANT_URL == "https://q.example.com"


def test_collection_prefix_is_validated() -> None:
    assert make().QDRANT_COLLECTION_PREFIX == "dsh_kms"
    for bad in ("Dsh", "dsh-kms", "_x", "dsh__kms", "x" * 31):
        with pytest.raises(ValidationError):
            make(QDRANT_COLLECTION_PREFIX=bad)
