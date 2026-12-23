"""Provider-independent extractor interface.

Each format has its own extractor class; the registry (``extractors.get_extractor``) picks one
by format, so no module holds all format-specific logic in one conditional.

* ``validate_input`` - cheap structural checks before parsing (raises ``ExtractionFailed``).
* ``extract`` - parse and return an ``ExtractionResult`` (raw text, sections, metadata, warnings).
* ``get_metadata`` - the format-specific metadata of a result (title, author, dates …).
* ``get_extraction_report`` - a JSON-safe summary of a result, shared by every extractor.
"""

from abc import ABC, abstractmethod
from collections import Counter
from pathlib import Path
from typing import Any, ClassVar

from app.modules.extraction.types import (
    ExtractionContext,
    ExtractionFailed,
    ExtractionResult,
    InputFormat,
    Section,
    SectionKind,
)


class Extractor(ABC):
    format: ClassVar[InputFormat]
    name: ClassVar[str]
    version: ClassVar[str]  # bump when the output for the same input changes

    @property
    def engine(self) -> str:
        return f"{self.name} {self.version}"

    def validate_input(self, path: Path, context: ExtractionContext) -> None:
        size = path.stat().st_size
        if size == 0:
            raise ExtractionFailed("empty_input", "The input is empty.")
        if size != context.input_size:
            raise ExtractionFailed("input_size_mismatch", "The input does not match its recorded size.")

    @abstractmethod
    def extract(self, path: Path, context: ExtractionContext) -> ExtractionResult: ...

    def get_metadata(self, result: ExtractionResult) -> dict[str, Any]:
        return dict(result.metadata)

    def get_extraction_report(self, result: ExtractionResult) -> dict[str, Any]:
        kinds = Counter(section.kind.value for section in result.sections)
        return {
            "extractor": result.extractor,
            "extractor_version": result.extractor_version,
            "engine": result.engine,
            "status": result.status.value,
            "extracted_at": result.extracted_at,
            "page_count": result.page_count,
            "sections": dict(kinds),
            "raw_chars": len(result.raw_text),
            "warnings": list(result.warnings),
        }

    def _result(self, raw_text: str, sections: list[Section], **kwargs: Any) -> ExtractionResult:
        return ExtractionResult(
            extractor=self.format.value,
            extractor_version=self.version,
            engine=self.engine,
            raw_text=raw_text,
            sections=sections,
            **kwargs,
        )


def join_sections(sections: list[Section]) -> str:
    """Plain raw text: blocks separated by a blank line, PDF pages by a form feed."""
    parts: list[str] = []
    page: int | None = None
    for section in sections:
        if section.page is not None and page is not None and section.page != page:
            parts.append("\f")
        page = section.page if section.page is not None else page
        parts.append(section.text)
    text = ""
    for part in parts:
        if part == "\f":
            text = text.rstrip("\n") + "\n\f\n"
        else:
            text += part + "\n\n"
    return text.rstrip("\n") + ("\n" if text else "")


def check_text_budget(total: int, limits_chars: int) -> None:
    if total > limits_chars:
        raise ExtractionFailed("output_too_large", "The extracted text exceeds the allowed size.")


def heading(text: str, level: int, page: int | None = None) -> Section:
    return Section(SectionKind.HEADING, text, level=max(1, min(level, 6)), page=page)
