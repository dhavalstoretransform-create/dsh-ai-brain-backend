"""Streaming upload reception (Stage 3.3): size limits, SHA-256, format checks, cleanup.

The request body is streamed straight into a private temporary file while it is hashed, sized and
inspected, so a large upload is never held in memory. Any failure, including a client that
disconnects half-way, deletes the temporary file. The caller moves a successful file into storage
and must call ``ReceivedFile.discard()`` afterwards.

Nothing the client says is trusted: the file name is reduced to a safe display name, the
Content-Type header is ignored, and the format is detected from the bytes (``file_validation``).
"""

import asyncio
import hashlib
import logging
import os
import re
import tempfile
import time
import unicodedata
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from starlette.requests import ClientDisconnect

from app.core.exceptions import AppError, InvalidInputError
from app.modules.knowledge.file_validation import (
    MIME_TYPES,
    FileFormat,
    FileInspector,
    FileRejectedError,
    expected_format,
)

logger = logging.getLogger(__name__)

TEMP_DIR_NAME = "dsh-ai-brain-uploads"
STALE_TEMP_SECONDS = 24 * 3600
MAX_FILENAME_LENGTH = 255
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_UNSAFE_FILENAME_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)


class UploadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    message = "The file is larger than the allowed maximum."

    def __init__(self, max_bytes: int) -> None:
        super().__init__(details=[{"field": "file", "message": f"Maximum size is {max_bytes} bytes."}])
        self.reason = "too_large"


class UploadIncompleteError(AppError):
    status_code = 400
    code = "upload_incomplete"
    message = "The upload was interrupted or its size does not match Content-Length."
    reason = "incomplete"


class ChecksumMismatchError(InvalidInputError):
    reason = "checksum_mismatch"

    def __init__(self) -> None:
        super().__init__("X-Content-SHA256", "The uploaded bytes do not match the supplied SHA-256 checksum.")


@dataclass(slots=True)
class ReceivedFile:
    path: Path
    size: int
    sha256: str
    file_format: FileFormat
    filename: str
    warnings: list[str] = field(default_factory=list)

    @property
    def mime_type(self) -> str:
        return MIME_TYPES[self.file_format]

    @property
    def extension(self) -> str:
        return self.file_format.value

    def discard(self) -> None:
        self.path.unlink(missing_ok=True)


def upload_temp_dir() -> Path:
    path = Path(tempfile.gettempdir()) / TEMP_DIR_NAME
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def purge_stale_temp_files(directory: Path | None = None, *, older_than: float = STALE_TEMP_SECONDS) -> int:
    """Remove temp files left behind by a crashed process. Returns the number removed."""
    directory = directory or upload_temp_dir()
    cutoff = time.time() - older_than
    removed = 0
    for entry in os.scandir(directory):
        try:
            if entry.is_file() and entry.name.startswith("upload-") and entry.stat().st_mtime < cutoff:
                os.unlink(entry.path)
                removed += 1
        except OSError:
            continue
    return removed


def sanitize_filename(raw: str | None) -> str:
    """Display-only name: never used for paths. Percent-decoded, last path segment, safe characters."""
    if raw is None or not raw.strip():
        raise InvalidInputError("X-Filename", "A file name is required.")
    try:
        name = unquote(raw.strip(), errors="strict") if "%" in raw else raw.strip()
    except UnicodeDecodeError:
        raise InvalidInputError("X-Filename", "The file name must be UTF-8 (percent-encoded).") from None
    name = re.split(r"[/\\]", name)[-1]  # drop any directory part (path traversal)
    name = unicodedata.normalize("NFC", name)
    name = _UNSAFE_FILENAME_CHARS.sub("_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name or name.startswith(".") or _WINDOWS_RESERVED.match(name):
        name = f"_{name}" if name else ""
    if not name or set(name) <= {"_", " ", "."}:
        raise InvalidInputError("X-Filename", "The file name is not valid.")
    if len(name) > MAX_FILENAME_LENGTH:
        stem, dot, extension = name.rpartition(".")
        keep = MAX_FILENAME_LENGTH - (len(extension) + 1 if dot else 0)
        name = f"{(stem if dot else name)[:keep]}{'.' + extension if dot else ''}"
    return name


def parse_checksum(value: str | None) -> str | None:
    if value is None:
        return None
    checksum = value.strip().lower()
    if not _SHA256.match(checksum):
        raise InvalidInputError("X-Content-SHA256", "Must be a SHA-256 hex digest.")
    return checksum


async def receive_upload(
    stream: AsyncIterator[bytes],
    *,
    filename: str,
    max_bytes: int,
    declared_length: int | None,
    expected_sha256: str | None = None,
    temp_dir: Path | None = None,
) -> ReceivedFile:
    """Stream ``stream`` into a temp file and validate it. The temp file is removed on any error."""
    file_format = expected_format(filename)  # refuse unsupported extensions before reading
    if declared_length is not None and declared_length > max_bytes:
        raise UploadTooLargeError(max_bytes)

    directory = temp_dir or upload_temp_dir()
    await asyncio.to_thread(purge_stale_temp_files, directory)
    handle = tempfile.NamedTemporaryFile(prefix="upload-", suffix=".bin", dir=directory, delete=False)
    path = Path(handle.name)
    digest = hashlib.sha256()
    inspector = FileInspector(expected=file_format)
    size = 0
    try:
        try:
            async for chunk in stream:
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise UploadTooLargeError(max_bytes)
                digest.update(chunk)
                inspector.feed(chunk)
                await asyncio.to_thread(handle.write, chunk)
        except ClientDisconnect:
            raise UploadIncompleteError() from None
        finally:
            handle.close()
        if declared_length is not None and size != declared_length:
            raise UploadIncompleteError()
        checksum = digest.hexdigest()
        if expected_sha256 is not None and checksum != expected_sha256:
            raise ChecksumMismatchError()
        await asyncio.to_thread(inspector.finish, path, size)
        return ReceivedFile(
            path=path,
            size=size,
            sha256=checksum,
            file_format=file_format,
            filename=filename,
            warnings=sorted(inspector.warnings),
        )
    except BaseException:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        raise


def rejection_reason(error: BaseException) -> str:
    """Stable reason code for audit rows (never the file name or content)."""
    if isinstance(error, FileRejectedError | UploadTooLargeError | ChecksumMismatchError):
        return error.reason
    if isinstance(error, UploadIncompleteError):
        return "incomplete"
    return "invalid"
