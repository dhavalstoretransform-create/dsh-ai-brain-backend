"""Real Qdrant (docker compose) connectivity."""

import asyncio

import pytest

from app.core.config import Settings
from app.integrations.qdrant.client import QdrantConnection

pytestmark = [pytest.mark.qdrant, pytest.mark.anyio]


async def test_ping_with_configured_api_key(settings: Settings) -> None:
    qdrant = QdrantConnection(settings)
    try:
        async with asyncio.timeout(5):
            await qdrant.ping()
    finally:
        await qdrant.close()


async def test_missing_api_key_is_rejected(settings: Settings) -> None:
    qdrant = QdrantConnection(settings.model_copy(update={"QDRANT_API_KEY": None}))
    try:
        with pytest.raises(Exception):  # noqa: B017 - any auth failure is acceptable
            async with asyncio.timeout(5):
                await qdrant.ping()
    finally:
        await qdrant.close()
