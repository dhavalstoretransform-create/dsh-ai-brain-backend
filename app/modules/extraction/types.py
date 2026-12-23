"""Shared extraction types: the consistent result every extractor returns.

No settings or database imports: this module is loaded inside the sandbox process.
"""

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class InputFormat(StrEnum):
    HTML = "html"
    PDF = "pdf"
    DOCX = "docx"
    TXT = "txt"


class ExtractionStatus(StrEnum):
    SUCCEEDED = "succeeded"
    EMPTY = "empty"  # parsed fine, but no text
    OCR_REQUIRED = "ocr_required"  # image-only / scanned PDF: OCR is out of scope (Stage 3.5)
    FAILED = "failed"


class SectionKind(StrEnum):
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST_ITEM = "list_item"
    TABLE = "table"
    PREFORMATTED = "preformatted"
    QUOTE = "quote"


@dataclass(slots=True)
class Section:
    kind: SectionKind
    text: str
    level: int = 0  # heading level (1-6) or list nesting depth
    page: int | None = None  # 1-based PDF page
    rows: list[list[str]] | None = None  # tables: cell text per row

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return {k: v for k, v in data.items() if v not in (None, 0) or k in ("kind", "text")}


@dataclass(slots=True)
class ExtractionLimits:
    max_text_chars: int = 10_000_000
    max_pdf_pages: int = 1_000
    max_sections: int = 200_000
    max_html_nodes: int = 500_000


@dataclass(slots=True)
class ExtractionContext:
    """What the worker knows about the input (never the raw bytes themselves)."""

    format: InputFormat
    input_sha256: str
    input_size: int
    content_type: str | None = None  # HTML: from the HTTP response
    source_url: str | None = None
    http_headers: dict[str, str] = field(default_factory=dict)
    limits: ExtractionLimits = field(default_factory=ExtractionLimits)


class ExtractionFailed(Exception):
    """Extraction could not produce text. ``code`` is stable and safe to store and show."""

    def __init__(self, code: str, message: str = "", *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.message = message or code
        self.retryable = retryable


@dataclass(slots=True)
class ExtractionResult:
    """The consistent result of every extractor (before normalisation)."""

    extractor: str  # html / pdf / docx / txt
    extractor_version: str
    engine: str  # library and version, e.g. "pypdf 7.4.2"
    raw_text: str
    sections: list[Section] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    page_count: int | None = None
    status: ExtractionStatus = ExtractionStatus.SUCCEEDED
    extracted_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def warn(self, code: str) -> None:
        if code not in self.warnings:
            self.warnings.append(code)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
