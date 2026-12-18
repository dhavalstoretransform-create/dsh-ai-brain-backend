"""File storage contract (local disk now, object storage later via ``STORAGE_PROVIDER``)."""

from typing import Protocol


class FileStorage(Protocol):
    async def save(self, key: str, data: bytes, *, content_type: str) -> str: ...

    async def read(self, key: str) -> bytes: ...

    async def delete(self, key: str) -> None: ...
