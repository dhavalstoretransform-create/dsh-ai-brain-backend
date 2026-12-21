"""Upload format checks for knowledge documents (Stage 3.3). No content is extracted here.

Accepted formats (initial allowlist): PDF, DOCX and plain UTF-8 text.

Trust nothing the client says:

* The format is decided by the file's **signature** (first bytes), not by the client's
  Content-Type or file name.
* The file name's extension must name the same format. ``report.pdf.exe`` and an executable
  renamed to ``.pdf`` are both refused.
* Format checks are structural only and never execute or render the file:
  * **PDF:** must start with ``%PDF-`` and end with ``%%EOF`` near the end (catches truncation).
    Active-content markers (``/JavaScript``, ``/Launch``, ``/EmbeddedFile`` …) are recorded as
    warnings for the reviewer; they are not executed.
  * **DOCX:** a ZIP whose central directory (read without decompressing) holds
    ``[Content_Types].xml`` and ``word/document.xml``. Macro projects, unsafe member names,
    too many members and suspicious compression ratios (ZIP bombs) are refused.
  * **TXT:** strict UTF-8 (BOM allowed), no NUL or other control bytes except tab, LF, CR
    and form feed.
"""

import codecs
import re
import zipfile
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from app.core.exceptions import InvalidInputError


class FileFormat(StrEnum):
    PDF = "pdf"
    DOCX = "docx"
    TXT = "txt"


MIME_TYPES = {
    FileFormat.PDF: "application/pdf",
    FileFormat.DOCX: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    FileFormat.TXT: "text/plain",
}
EXTENSIONS = {FileFormat.PDF: {"pdf"}, FileFormat.DOCX: {"docx"}, FileFormat.TXT: {"txt"}}

_PDF_MAGIC = b"%PDF-"
_ZIP_MAGIC = b"PK\x03\x04"
_PDF_EOF_WINDOW = 1024
_PDF_ACTIVE_MARKERS = (b"/JavaScript", b"/JS", b"/Launch", b"/EmbeddedFile", b"/OpenAction", b"/AA", b"/XFA")
_MARKER_OVERLAP = max(len(m) for m in _PDF_ACTIVE_MARKERS)

DOCX_MAX_MEMBERS = 2_000
DOCX_MAX_UNCOMPRESSED = 256 * 1024 * 1024
DOCX_MAX_RATIO = 100  # per member, uncompressed / compressed
_DOCX_REQUIRED = ("[Content_Types].xml", "word/document.xml")
_DOCX_MAIN_TYPE = b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
_DOCX_CONTENT_TYPES_LIMIT = 1024 * 1024

# Bytes 0x00-0x1f and 0x7f except tab, LF, FF and CR.
_TEXT_FORBIDDEN = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")


class FileRejectedError(InvalidInputError):
    """422 with a stable ``reason`` code (used in audit rows) and a safe message."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__("file", message)


@dataclass(slots=True)
class FileInspector:
    """Fed chunk by chunk while the upload streams; ``finish`` runs the whole-file checks."""

    expected: FileFormat
    _head: bytes = b""
    _format: FileFormat | None = None
    _tail: bytes = b""
    _decoder: codecs.IncrementalDecoder | None = None
    warnings: set[str] = field(default_factory=set)

    def feed(self, chunk: bytes) -> None:
        if self._format is None:
            self._head += chunk
            if len(self._head) >= 8:
                self._start()
            return
        self._consume(chunk)

    def _start(self) -> None:
        self._detect()
        head, self._head = self._head, b""
        self._consume(head)

    def _consume(self, chunk: bytes) -> None:
        if self._format is FileFormat.TXT:
            self._check_text(chunk, final=False)
        elif self._format is FileFormat.PDF:
            window = self._tail + chunk
            for marker in _PDF_ACTIVE_MARKERS:
                if marker in window:
                    self.warnings.add(f"pdf_active_content:{marker.decode().lstrip('/')}")
            self._tail = window[-max(_PDF_EOF_WINDOW, _MARKER_OVERLAP) :]

    def _detect(self) -> None:
        head = self._head
        if head.startswith(_PDF_MAGIC):
            detected = FileFormat.PDF
        elif head.startswith(_ZIP_MAGIC):
            detected = FileFormat.DOCX
        else:
            detected = FileFormat.TXT  # no signature: must then pass the strict text checks
        if detected is not self.expected:
            raise FileRejectedError(
                "type_mismatch", "The file content does not match its extension or is not a supported type."
            )
        self._format = detected
        if detected is FileFormat.TXT:
            self._decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="strict")

    def _check_text(self, chunk: bytes, *, final: bool) -> None:
        assert self._decoder is not None
        try:
            text = self._decoder.decode(chunk, final=final)
        except UnicodeDecodeError:
            raise FileRejectedError("invalid_text", "Text files must be UTF-8 encoded.") from None
        if _TEXT_FORBIDDEN.search(text):
            raise FileRejectedError(
                "invalid_text", "Text files must not contain binary or control characters."
            )

    def finish(self, path: Path, size: int) -> FileFormat:
        if size == 0:
            raise FileRejectedError("empty", "The file is empty.")
        if self._format is None:  # shorter than the signature window
            self._start()
        if self._format is FileFormat.TXT:
            self._check_text(b"", final=True)
        elif self._format is FileFormat.PDF:
            if b"%%EOF" not in self._tail[-_PDF_EOF_WINDOW:]:
                raise FileRejectedError("truncated", "The PDF file is truncated or corrupt.")
        elif self._format is FileFormat.DOCX:
            _check_docx(path)
        assert self._format is not None
        return self._format


def _check_docx(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()  # central directory only: nothing is decompressed
            if len(members) > DOCX_MAX_MEMBERS:
                raise FileRejectedError("archive_limits", "The DOCX file has too many parts.")
            names = set()
            total = 0
            for info in members:
                name = info.filename
                if name.startswith(("/", "\\")) or ".." in name.split("/") or "\\" in name or ":" in name:
                    raise FileRejectedError("unsafe_archive", "The DOCX file contains unsafe part names.")
                if info.flag_bits & 0x1:
                    raise FileRejectedError("unsafe_archive", "Encrypted DOCX files are not supported.")
                total += info.file_size
                if info.file_size > 1024 * 1024 and info.file_size > DOCX_MAX_RATIO * max(
                    info.compress_size, 1
                ):
                    raise FileRejectedError("archive_limits", "The DOCX file is compressed suspiciously.")
                names.add(name)
            if total > DOCX_MAX_UNCOMPRESSED:
                raise FileRejectedError("archive_limits", "The DOCX file expands beyond the allowed size.")
            if not all(required in names for required in _DOCX_REQUIRED):
                raise FileRejectedError("type_mismatch", "The file is not a Word (DOCX) document.")
            lowered = {n.lower() for n in names}
            if any(n.endswith("vbaproject.bin") or n.endswith("vbadata.xml") for n in lowered):
                raise FileRejectedError("macro", "Documents with macros are not accepted.")
            info = archive.getinfo("[Content_Types].xml")
            if info.file_size > _DOCX_CONTENT_TYPES_LIMIT:
                raise FileRejectedError("archive_limits", "The DOCX file is malformed.")
            with archive.open(info) as handle:
                content_types = handle.read(_DOCX_CONTENT_TYPES_LIMIT)
            if b"macroEnabled" in content_types:
                raise FileRejectedError("macro", "Documents with macros are not accepted.")
            if _DOCX_MAIN_TYPE not in content_types:
                raise FileRejectedError("type_mismatch", "The file is not a Word (DOCX) document.")
    except FileRejectedError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, KeyError, OSError, EOFError, RuntimeError, ValueError):
        raise FileRejectedError("truncated", "The DOCX file is truncated or corrupt.") from None


def expected_format(filename: str) -> FileFormat:
    """The format named by the (already sanitised) file name's last extension."""
    _, dot, extension = filename.rpartition(".")
    extension = extension.lower() if dot else ""
    for file_format, extensions in EXTENSIONS.items():
        if extension in extensions:
            return file_format
    raise FileRejectedError("unsupported_type", "Only PDF, DOCX and TXT files are accepted.")
