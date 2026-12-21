"""Local-disk storage adapter (development and single-server deployments).

* Files live under ``STORAGE_LOCAL_ROOT``, a private directory that is never served by the web
  server, so there are no public URLs.
* Every key is validated and resolved; the resolved path must stay inside the root (no traversal,
  no symlink escape).
* Writes go to a ``.part`` file in the destination directory and are moved into place
  atomically, so a crash never leaves a half-written object under its final key.
* Existing objects are never overwritten.
* Blocking file I/O runs in worker threads.
"""

import asyncio
import logging
import os
import shutil
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

from app.integrations.storage.base import (
    ObjectExistsError,
    ObjectInfo,
    ObjectNotFoundError,
    StorageError,
    validate_object_key,
)

logger = logging.getLogger(__name__)


class LocalFileStorage:
    provider = "local"

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        try:
            validate_object_key(key)
        except ValueError:
            raise StorageError() from None
        path = (self._root / key).resolve()
        if not path.is_relative_to(self._root) or path == self._root:
            raise StorageError()
        return path

    async def put_object(self, key: str, source: Path, *, content_type: str) -> ObjectInfo:
        target = self._path(key)

        def _put() -> ObjectInfo:
            if target.exists():
                raise ObjectExistsError()
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(f".{target.name}.{uuid.uuid4().hex}.part")
            try:
                shutil.copyfile(source, partial)
                if target.exists():  # re-check just before the atomic move
                    raise ObjectExistsError()
                os.replace(partial, target)
            finally:
                partial.unlink(missing_ok=True)
            return ObjectInfo(key=key, size=target.stat().st_size)

        try:
            return await asyncio.to_thread(_put)
        except StorageError:
            raise
        except OSError:
            logger.exception("local storage write failed")
            raise StorageError() from None

    async def get_object(self, key: str, *, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        path = self._path(key)
        try:
            handle = await asyncio.to_thread(path.open, "rb")
        except FileNotFoundError:
            raise ObjectNotFoundError() from None
        except OSError:
            logger.exception("local storage read failed")
            raise StorageError() from None
        try:
            while chunk := await asyncio.to_thread(handle.read, chunk_size):
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)

    async def delete_object(self, key: str) -> None:
        path = self._path(key)
        try:
            await asyncio.to_thread(path.unlink, missing_ok=True)
        except OSError:
            logger.exception("local storage delete failed")
            raise StorageError() from None

    async def object_exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._path(key).is_file)

    async def get_metadata(self, key: str) -> ObjectInfo | None:
        path = self._path(key)
        try:
            size = (await asyncio.to_thread(path.stat)).st_size
        except FileNotFoundError:
            return None
        return ObjectInfo(key=key, size=size)
