"""Versioned chunking configuration.

A configuration is a frozen, validated value. Its ``config_hash`` (SHA-256 of the canonical JSON
of every setting plus the strategy version and the tokenizer) identifies a chunking result:
the same extraction chunked with the same hash is reused, never duplicated; any change (a
setting, the algorithm version, the tokenizer) produces a new, separately identifiable run.
"""

import hashlib
import json
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.config import TOKENIZER_NAME_PATTERN, Settings
from app.modules.chunking.tokenizer import TOKENIZER_NAME, hf_tokenizer_name

STRATEGY = "structure_recursive"
# Bump when the algorithm's output changes for the same input and settings.
STRATEGY_VERSION = "1.0"
# Bump when the text sent to the embedding model is assembled differently (see chunker).
EMBEDDING_INPUT_VERSION = "1"


class ChunkingConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    target_tokens: int = Field(default=500, ge=50, le=8000)
    max_tokens: int = Field(default=700, ge=64, le=8000)
    min_tokens: int = Field(default=100, ge=1, le=4000)
    overlap_tokens: int = Field(default=75, ge=0, le=2000)
    max_overlap_ratio: float = Field(default=0.2, ge=0, le=0.5)
    # A section split into several chunks also gets one parent chunk holding the whole section,
    # when the section fits in this many tokens. Parents are context, never embedded. 0 = off.
    parent_max_tokens: int = Field(default=2000, ge=0, le=16_000)
    max_chunks: int = Field(default=5000, ge=1, le=100_000)
    # Which tokenizer counts the sizes above (see ``tokenizer.py``); part of the hash.
    tokenizer: str = Field(
        default=TOKENIZER_NAME,
        pattern=rf"^({TOKENIZER_NAME_PATTERN})$",
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if not self.min_tokens < self.target_tokens <= self.max_tokens:
            raise ValueError("chunk sizes must satisfy min_tokens < target_tokens <= max_tokens")
        if self.overlap_tokens >= self.min_tokens:
            raise ValueError("overlap_tokens must be smaller than min_tokens")
        if self.overlap_tokens > self.max_tokens * self.max_overlap_ratio:
            raise ValueError("overlap_tokens exceeds max_overlap_ratio of max_tokens")
        if self.parent_max_tokens and self.parent_max_tokens <= self.max_tokens:
            raise ValueError("parent_max_tokens must be 0 or larger than max_tokens")
        return self

    @classmethod
    def from_settings(cls, settings: Settings) -> "ChunkingConfig":
        return cls(
            target_tokens=settings.CHUNK_TARGET_TOKENS,
            max_tokens=settings.CHUNK_MAX_TOKENS,
            min_tokens=settings.CHUNK_MIN_TOKENS,
            overlap_tokens=settings.CHUNK_OVERLAP_TOKENS,
            max_overlap_ratio=settings.CHUNK_MAX_OVERLAP_RATIO,
            parent_max_tokens=settings.CHUNK_PARENT_MAX_TOKENS,
            max_chunks=settings.CHUNK_MAX_CHUNKS_PER_VERSION,
            tokenizer=chunk_tokenizer(settings),
        )

    def snapshot(self) -> dict[str, Any]:
        """Everything that determines the output, as stored on the run and hashed."""
        return {
            "strategy": STRATEGY,
            "strategy_version": STRATEGY_VERSION,
            "embedding_input_version": EMBEDDING_INPUT_VERSION,
            **self.model_dump(),
        }

    @property
    def config_hash(self) -> str:
        # max_chunks is a safety limit, not part of the output: changing it must not re-chunk.
        identity = {k: v for k, v in self.snapshot().items() if k != "max_chunks"}
        canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


def chunk_tokenizer(settings: Settings) -> str:
    """``CHUNK_TOKENIZER=auto``: count chunk sizes with the embedding model's own tokenizer when
    it is a local Hugging Face model (exact sizes for the model that embeds them), otherwise
    with the bundled cl100k_base."""
    if settings.CHUNK_TOKENIZER != "auto":
        return settings.CHUNK_TOKENIZER
    if settings.EMBEDDING_PROVIDER == "huggingface_local" and settings.EMBEDDING_MODEL:
        return hf_tokenizer_name(settings.EMBEDDING_MODEL, settings.EMBEDDING_MODEL_REVISION)
    return TOKENIZER_NAME
