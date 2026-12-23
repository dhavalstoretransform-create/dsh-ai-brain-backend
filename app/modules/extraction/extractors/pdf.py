"""PDF text extraction with pypdf (pure Python).

* Page by page; page boundaries are kept (each section carries its page number, raw text uses
  a form feed between pages). pypdf's default text mode follows the content-stream order, which
  gives basic reading order for ordinary single-column documents.
* Page count is checked against ``max_pdf_pages`` before any page is parsed.
* Encrypted PDFs are tried with an empty password only (common "owner-password only" files);
  otherwise they fail with ``encrypted``.
* Image-only / scanned documents (pages with images but almost no text) are reported as
  ``ocr_required``; OCR itself is out of scope.
* pypdf never executes JavaScript, launches programs or fetches URLs. Its decompression limits
  apply, and the sandbox adds memory and time limits on top.
"""

from pathlib import Path
from typing import Any

import pypdf
from pypdf.errors import DependencyError, FileNotDecryptedError, PdfReadError, PdfStreamError

from app.modules.extraction.extractors.base import Extractor, check_text_budget, join_sections
from app.modules.extraction.types import (
    ExtractionContext,
    ExtractionFailed,
    ExtractionResult,
    ExtractionStatus,
    InputFormat,
    Section,
    SectionKind,
)

MIN_CHARS_PER_PAGE = 20  # a page with an image and less text than this looks scanned
_PARAGRAPH_SPLIT = "\n\n"


def _has_images(page: Any) -> bool:
    try:
        resources = page.get("/Resources")
        resources = resources.get_object() if resources is not None else None
        xobjects = resources.get("/XObject") if resources else None
        xobjects = xobjects.get_object() if xobjects is not None else None
        if not xobjects:
            return False
        return any(xobjects[name].get_object().get("/Subtype") == "/Image" for name in xobjects)
    except Exception:  # noqa: BLE001 - malformed resources: treat as "unknown", not fatal
        return False


def _meta(reader: pypdf.PdfReader) -> dict[str, Any]:
    info: dict[str, Any] = {}
    try:
        meta = reader.metadata
    except Exception:  # noqa: BLE001 - a broken info dictionary must not stop extraction
        return info
    if not meta:
        return info
    for key, attr in (("title", "title"), ("author", "author"), ("subject", "subject")):
        try:
            value = getattr(meta, attr)
        except Exception:  # noqa: BLE001
            value = None
        if isinstance(value, str) and value.strip():
            info[key] = value.strip()[:500]
    for key, attr in (("created_at", "creation_date"), ("modified_at", "modification_date")):
        try:
            value = getattr(meta, attr)
        except Exception:  # noqa: BLE001 - unparsable PDF dates are dropped, not guessed
            value = None
        if value is not None:
            info[key] = value.isoformat()
    return info


class PdfExtractor(Extractor):
    format = InputFormat.PDF
    name = "pypdf"
    version = "1.0"

    @property
    def engine(self) -> str:
        return f"pypdf {pypdf.__version__}"

    def validate_input(self, path: Path, context: ExtractionContext) -> None:
        super().validate_input(path, context)
        with path.open("rb") as handle:
            if not handle.read(5).startswith(b"%PDF-"):
                raise ExtractionFailed("malformed_pdf", "The file is not a PDF.")

    def extract(self, path: Path, context: ExtractionContext) -> ExtractionResult:
        self.validate_input(path, context)
        limits = context.limits
        try:
            reader = pypdf.PdfReader(str(path), strict=False)
            if reader.is_encrypted:
                try:
                    if not reader.decrypt(""):
                        raise ExtractionFailed("encrypted", "The PDF is password protected.")
                except (FileNotDecryptedError, NotImplementedError, DependencyError):
                    raise ExtractionFailed("encrypted", "The PDF is password protected.") from None
            page_count = len(reader.pages)
            if page_count == 0:
                raise ExtractionFailed("malformed_pdf", "The PDF has no pages.")
            if page_count > limits.max_pdf_pages:
                raise ExtractionFailed(
                    "too_many_pages", f"The PDF has more than {limits.max_pdf_pages} pages."
                )
            sections: list[Section] = []
            total = 0
            image_only_pages: list[int] = []
            empty_pages = 0
            warnings: list[str] = []
            for number, page in enumerate(reader.pages, start=1):
                try:
                    text = page.extract_text() or ""
                except (PdfReadError, PdfStreamError, ValueError, KeyError, TypeError, AttributeError):
                    text = ""
                    if "page_text_error" not in warnings:
                        warnings.append("page_text_error")
                text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
                blocks = [b.strip() for b in text.split(_PARAGRAPH_SPLIT) if b.strip()]
                if sum(len(b) for b in blocks) < MIN_CHARS_PER_PAGE and _has_images(page):
                    image_only_pages.append(number)
                if not blocks:
                    empty_pages += 1
                for block in blocks:
                    total += len(block)
                    check_text_budget(total, limits.max_text_chars)
                    sections.append(Section(SectionKind.PARAGRAPH, block, page=number))
                if len(sections) > limits.max_sections:
                    raise ExtractionFailed("output_too_large", "The PDF has too many text blocks.")
            metadata: dict[str, object] = {
                "page_count": page_count,
                "empty_pages": empty_pages,
                **_meta(reader),
            }
            if image_only_pages:
                metadata["image_only_pages"] = image_only_pages[:100]
        except ExtractionFailed:
            raise
        except MemoryError:
            raise ExtractionFailed("memory_limit", "The PDF needs more memory than allowed.") from None
        except RecursionError:
            raise ExtractionFailed("malformed_pdf", "The PDF structure is too deeply nested.") from None
        except Exception:  # noqa: BLE001 - any parser failure on untrusted input is "malformed"
            raise ExtractionFailed("malformed_pdf", "The PDF is malformed or unsupported.") from None

        result = self._result(join_sections(sections), sections, metadata=metadata, page_count=page_count)
        for code in warnings:
            result.warn(code)
        if empty_pages and sections:
            result.warn("pdf_pages_without_text")
        mostly_scanned = len(image_only_pages) * 2 >= page_count and total < MIN_CHARS_PER_PAGE * page_count
        if image_only_pages and (not sections or mostly_scanned):
            # Image-only / scanned: report that OCR would be required (OCR is out of scope).
            result.status = ExtractionStatus.OCR_REQUIRED
            result.warn("ocr_required")
        elif image_only_pages:
            result.warn("ocr_required_some_pages")
        elif not sections:
            result.status = ExtractionStatus.EMPTY
        return result
