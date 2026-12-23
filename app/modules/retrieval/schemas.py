"""Request and response bodies of the retrieval search endpoint (Stage 3.8.4)."""

import uuid

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

# A hard cap before anything is read: the configured limit (QUERY_EMBEDDING_MAX_QUERY_CHARS, at
# most 20 000 after normalisation) is checked by the service, so that refusals are audited.
MAX_RAW_QUERY_CHARS = 40_000


class RetrievalSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: StrictStr = Field(max_length=MAX_RAW_QUERY_CHARS, description="The question, in English.")
    limit: StrictInt | None = Field(
        default=None,
        description="Results wanted (default RETRIEVAL_DEFAULT_LIMIT, at most RETRIEVAL_MAX_LIMIT).",
    )


class RetrievalResult(BaseModel):
    rank: int
    score: float = Field(description="Cosine similarity between the query and the chunk (higher is closer).")
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    document_title: str
    source_url: str | None
    chunk_index: int
    heading_path: list[str]
    page_start: int | None
    page_end: int | None
    content: str


class RetrievalSearchResponse(BaseModel):
    agent_key: str
    limit: int
    count: int = Field(
        description="Results returned. Not the number of matching chunks: candidates the agent may not "
        "use are left out, so fewer than limit can come back."
    )
    results: list[RetrievalResult]
