"""File storage adapters implementing ``base.FileStorage`` (selected by ``STORAGE_PROVIDER``)."""

from app.core.config import Settings
from app.integrations.storage.base import FileStorage, StorageError
from app.integrations.storage.local import LocalFileStorage


def create_storage(settings: Settings) -> FileStorage:
    if settings.STORAGE_PROVIDER == "local":
        return LocalFileStorage(settings.STORAGE_LOCAL_ROOT)
    # No production object store has been chosen yet; fail closed instead of guessing.
    raise StorageError()
