"""Vector validation and the storage format (little-endian float32, 4 bytes per dimension)."""

import hashlib
import math
import struct
from array import array


class InvalidVectorError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code = code
        self.message = message


def validate_vectors(vectors: object, *, expected_count: int, dimensions: int) -> list[list[float]]:
    """Accept exactly ``expected_count`` vectors of ``dimensions`` finite numbers, none all-zero
    (a zero vector has no direction and breaks cosine similarity). Anything else is refused."""
    if not isinstance(vectors, list) or len(vectors) != expected_count:
        raise InvalidVectorError(
            "vector_count_mismatch", "The provider returned the wrong number of vectors."
        )
    checked: list[list[float]] = []
    for vector in vectors:
        if not isinstance(vector, list | tuple) or len(vector) != dimensions:
            raise InvalidVectorError(
                "vector_dimension_mismatch", "A vector has the wrong number of dimensions."
            )
        values: list[float] = []
        for value in vector:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise InvalidVectorError("vector_not_numeric", "A vector contains a non-numeric value.")
            number = float(value)
            if not math.isfinite(number) or abs(number) > 3.4e38:  # NaN, inf, or not float32
                raise InvalidVectorError("vector_not_finite", "A vector contains NaN or infinite values.")
            values.append(number)
        if not any(values):
            raise InvalidVectorError("vector_all_zero", "A vector has no non-zero value.")
        checked.append(values)
    return checked


# How stored vectors are normalised, recorded on every embedding run. Every vector is scaled to
# unit length here, whatever the provider returned, so cosine similarity equals the dot product
# and vectors from any provider are treated identically.
NORMALIZATION = "l2"


def l2_normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(math.fsum(v * v for v in vector))
    if not math.isfinite(norm) or norm == 0.0:
        raise InvalidVectorError("vector_all_zero", "A vector cannot be normalised.")
    return [v / norm for v in vector]


def pack(vector: list[float]) -> bytes:
    data = array("f", vector)
    if struct.pack("=H", 1) != struct.pack("<H", 1):  # pragma: no cover - big-endian host
        data.byteswap()
    return data.tobytes()


def unpack(data: bytes, dimensions: int) -> list[float]:
    if len(data) != dimensions * 4:
        raise InvalidVectorError("vector_length_mismatch", "The stored vector has the wrong length.")
    values = array("f")
    values.frombytes(data)
    if struct.pack("=H", 1) != struct.pack("<H", 1):  # pragma: no cover - big-endian host
        values.byteswap()
    return values.tolist()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def space_key_for(
    provider: str, model: str, revision: str | None, dimensions: int, input_version: str
) -> str:
    """``provider:model[:revision]:dimensions:in<version>``. The revision (first 12 characters
    of the commit hash, when the provider knows it) keeps vectors of different weights apart.

    Pure, so the API (Stage 3.8.4) derives the same key as the embedding worker without loading
    a provider."""
    rev = f":{revision[:12]}" if revision else ""
    raw = f"{provider}:{model}{rev}:{dimensions}:in{input_version}".lower()
    safe = "".join(ch if ch.isalnum() or ch in "._:/-" else "-" for ch in raw)
    return safe[:200]
