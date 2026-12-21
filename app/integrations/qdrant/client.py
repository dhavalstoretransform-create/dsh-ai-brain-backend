"""Central Qdrant client.

One ``QdrantConnection`` per process, created in the FastAPI lifespan and stored on
``app.state.qdrant``. Construction does not contact the server; ``ping`` does.
Business code will reach Qdrant only through the ``VectorStore`` adapter built on
top of this (RAG stage), never by importing qdrant-client itself.
"""

import warnings
from urllib.parse import urlsplit

from fastapi import Request
from qdrant_client import AsyncQdrantClient

from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class QdrantConnection:
    def __init__(self, settings: Settings) -> None:
        api_key = settings.QDRANT_API_KEY.get_secret_value() if settings.QDRANT_API_KEY else None
        is_local = urlsplit(settings.QDRANT_URL).hostname in _LOCAL_HOSTS
        with warnings.catch_warnings():
            if is_local:
                # Plain HTTP with an API key is expected for the localhost-only dev container.
                warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
            self._client = AsyncQdrantClient(
                url=settings.QDRANT_URL,
                api_key=api_key,
                timeout=settings.QDRANT_TIMEOUT_SECONDS,
                check_compatibility=False,  # avoid a network call at construction time
            )

    @property
    def client(self) -> AsyncQdrantClient:
        return self._client

    async def ping(self) -> None:
        """List collections (an authenticated call). Raises on failure; callers bound it with a timeout."""
        await self._client.get_collections()

    async def close(self) -> None:
        await self._client.close()


def get_qdrant(request: Request) -> QdrantConnection:
    qdrant: QdrantConnection | None = getattr(request.app.state, "qdrant", None)
    if qdrant is None:
        raise ServiceUnavailableError()
    return qdrant
