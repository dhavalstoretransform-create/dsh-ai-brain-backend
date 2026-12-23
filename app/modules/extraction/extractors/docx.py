"""DOCX text extraction with python-docx (lxml, entity resolution disabled).

Before python-docx opens the package, the archive is checked again inside the sandbox (the
upload check already ran, but the extractor does not trust that alone):

* member count, total and per-member expansion limits (zip bombs), unsafe names, encryption;
* macro parts are rejected;
* every XML part is scanned for ``<!DOCTYPE`` / ``<!ENTITY`` and rejected (XXE / billion laughs);
* unexpected executable content (``.exe``, ``.dll``, OLE ``.bin`` objects …) is rejected.

Body content is read in document order: paragraphs (headings from ``Heading N`` / ``Title``
styles, list items from numbering or list styles) and tables, which are kept as rows of cells.
Headers, footers, comments and footnotes are not extracted (see the Stage 3.5 limitations).
"""

import zipfile
from pathlib import Path
from typing import Any

import docx
from docx.table import Table
from docx.text.paragraph import Paragraph

from app.modules.extraction.extractors.base import Extractor, check_text_budget, heading, join_sections
from app.modules.extraction.types import (
    ExtractionContext,
    ExtractionFailed,
    ExtractionResult,
    ExtractionStatus,
    InputFormat,
    Section,
    SectionKind,
)

MAX_MEMBERS = 2_000
MAX_UNCOMPRESSED = 256 * 1024 * 1024
MAX_RATIO = 100
_SCAN_CHUNK = 64 * 1024
_XML_FORBIDDEN = (b"<!DOCTYPE", b"<!ENTITY")
_OVERLAP = max(len(m) for m in _XML_FORBIDDEN)
_EXECUTABLE_SUFFIXES = (".exe", ".dll", ".com", ".bat", ".cmd", ".ps1", ".js", ".vbs", ".jar", ".scr")
_REQUIRED = ("[Content_Types].xml", "word/document.xml")
_PYDOCX_VERSION = getattr(docx, "__version__", "unknown")


def _scan_part(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> None:
    tail = b""
    read = 0
    with archive.open(info) as handle:
        while chunk := handle.read(_SCAN_CHUNK):
            read += len(chunk)
            if read > info.file_size:  # the stream expands beyond what the directory claims
                raise ExtractionFailed("archive_limits", "The DOCX file is malformed.")
            window = (tail + chunk).upper()
            if any(marker in window for marker in _XML_FORBIDDEN):
                raise ExtractionFailed("xml_doctype", "The DOCX file contains a forbidden XML declaration.")
            tail = chunk[-_OVERLAP:]


def check_archive(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > MAX_MEMBERS:
                raise ExtractionFailed("archive_limits", "The DOCX file has too many parts.")
            total = 0
            names: set[str] = set()
            for info in members:
                name = info.filename
                lowered = name.lower()
                if name.startswith(("/", "\\")) or ".." in name.split("/") or "\\" in name or ":" in name:
                    raise ExtractionFailed("unsafe_archive", "The DOCX file contains unsafe part names.")
                if info.flag_bits & 0x1:
                    raise ExtractionFailed("encrypted", "Encrypted DOCX files are not supported.")
                if lowered.endswith(("vbaproject.bin", "vbadata.xml")):
                    raise ExtractionFailed("macro", "Documents with macros are not accepted.")
                if lowered.endswith(_EXECUTABLE_SUFFIXES) or "/embeddings/" in lowered:
                    raise ExtractionFailed("unexpected_content", "The DOCX file contains embedded objects.")
                total += info.file_size
                if info.file_size > 1024 * 1024 and info.file_size > MAX_RATIO * max(info.compress_size, 1):
                    raise ExtractionFailed("archive_limits", "The DOCX file is compressed suspiciously.")
                names.add(name)
            if total > MAX_UNCOMPRESSED:
                raise ExtractionFailed("archive_limits", "The DOCX file expands beyond the allowed size.")
            if not all(required in names for required in _REQUIRED):
                raise ExtractionFailed("malformed_docx", "The file is not a Word (DOCX) document.")
            for info in members:
                if info.filename.lower().endswith((".xml", ".rels")):
                    _scan_part(archive, info)
    except ExtractionFailed:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, KeyError, OSError, EOFError, RuntimeError, ValueError):
        raise ExtractionFailed("malformed_docx", "The DOCX file is truncated or corrupt.") from None


def _style_name(paragraph: Paragraph) -> str:
    try:
        style = paragraph.style
    except (KeyError, ValueError, AttributeError):
        return ""
    return (style.name or "") if style is not None else ""


def _paragraph_section(paragraph: Paragraph) -> Section | None:
    text = paragraph.text.strip()
    if not text:
        return None
    style = _style_name(paragraph)
    if style == "Title":
        return heading(text, 1)
    if style.startswith("Heading "):
        suffix = style.removeprefix("Heading ").strip()
        return heading(text, int(suffix) if suffix.isdigit() else 1)
    p_pr = paragraph._p.pPr
    num_pr = p_pr.numPr if p_pr is not None else None
    if num_pr is not None or style.startswith("List"):
        level = 0
        if num_pr is not None and num_pr.ilvl is not None and num_pr.ilvl.val is not None:
            level = min(int(num_pr.ilvl.val), 8)
        return Section(SectionKind.LIST_ITEM, text, level=level + 1)
    if style in ("Quote", "Intense Quote"):
        return Section(SectionKind.QUOTE, text)
    return Section(SectionKind.PARAGRAPH, text)


def _table_section(table: Table) -> Section | None:
    rows: list[list[str]] = []
    for row in table.rows:
        cells: list[str] = []
        previous = None
        for cell in row.cells:
            if previous is not None and cell._tc is previous:  # merged cells repeat: keep one
                continue
            previous = cell._tc
            cells.append(" ".join(cell.text.split()))
        if any(cells):
            rows.append(cells)
    if not rows:
        return None
    text = "\n".join(" | ".join(row) for row in rows)
    return Section(SectionKind.TABLE, text, rows=rows)


def _core_metadata(document: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    try:
        core = document.core_properties
    except Exception:  # noqa: BLE001 - broken core properties must not stop extraction
        return meta
    for key in ("title", "author", "subject", "language"):
        attr = key
        value = getattr(core, attr, None)
        if isinstance(value, str) and value.strip():
            meta[key] = value.strip()[:500]
    for key, attr in (("created_at", "created"), ("modified_at", "modified")):
        value = getattr(core, attr, None)
        if value is not None:
            meta[key] = value.isoformat()
    return meta


class DocxExtractor(Extractor):
    format = InputFormat.DOCX
    name = "python-docx"
    version = "1.0"

    @property
    def engine(self) -> str:
        return f"python-docx {_PYDOCX_VERSION}"

    def validate_input(self, path: Path, context: ExtractionContext) -> None:
        super().validate_input(path, context)
        with path.open("rb") as handle:
            if handle.read(4) != b"PK\x03\x04":
                raise ExtractionFailed("malformed_docx", "The file is not a Word (DOCX) document.")
        check_archive(path)

    def extract(self, path: Path, context: ExtractionContext) -> ExtractionResult:
        self.validate_input(path, context)
        limits = context.limits
        sections: list[Section] = []
        total = 0
        try:
            document = docx.Document(str(path))
            for block in document.iter_inner_content():
                section = _paragraph_section(block) if isinstance(block, Paragraph) else _table_section(block)
                if section is None:
                    continue
                total += len(section.text)
                check_text_budget(total, limits.max_text_chars)
                sections.append(section)
                if len(sections) > limits.max_sections:
                    raise ExtractionFailed("output_too_large", "The document has too many text blocks.")
            metadata = _core_metadata(document)
        except ExtractionFailed:
            raise
        except MemoryError:
            raise ExtractionFailed("memory_limit", "The document needs more memory than allowed.") from None
        except Exception:  # noqa: BLE001 - any parser failure on untrusted input is "malformed"
            raise ExtractionFailed("malformed_docx", "The DOCX file is malformed or unsupported.") from None
        metadata["tables"] = sum(1 for s in sections if s.kind is SectionKind.TABLE)
        result = self._result(join_sections(sections), sections, metadata=metadata)
        if not sections:
            result.status = ExtractionStatus.EMPTY
        return result
