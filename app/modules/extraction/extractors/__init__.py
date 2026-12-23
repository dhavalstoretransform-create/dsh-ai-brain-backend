"""Extractor registry: one extractor class per input format."""

from app.modules.extraction.extractors.base import Extractor
from app.modules.extraction.extractors.docx import DocxExtractor
from app.modules.extraction.extractors.html import HtmlExtractor
from app.modules.extraction.extractors.pdf import PdfExtractor
from app.modules.extraction.extractors.txt import TxtExtractor
from app.modules.extraction.types import ExtractionFailed, InputFormat

_REGISTRY: dict[InputFormat, type[Extractor]] = {
    InputFormat.HTML: HtmlExtractor,
    InputFormat.PDF: PdfExtractor,
    InputFormat.DOCX: DocxExtractor,
    InputFormat.TXT: TxtExtractor,
}


def get_extractor(input_format: InputFormat | str) -> Extractor:
    try:
        return _REGISTRY[InputFormat(input_format)]()
    except (KeyError, ValueError):
        raise ExtractionFailed("unsupported_format", "This input format is not supported.") from None


def extractor_versions() -> dict[str, str]:
    """``format -> extractor version``: part of the idempotency key of an extraction."""
    return {fmt.value: cls.version for fmt, cls in _REGISTRY.items()}


__all__ = ["Extractor", "extractor_versions", "get_extractor"]
