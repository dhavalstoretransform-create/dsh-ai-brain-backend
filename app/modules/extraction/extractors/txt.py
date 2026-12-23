"""Plain text: strict UTF-8 (BOM allowed), normalised line endings, paragraphs kept."""

import re
from pathlib import Path

from app.modules.extraction.extractors.base import Extractor, check_text_budget, join_sections
from app.modules.extraction.types import (
    ExtractionContext,
    ExtractionFailed,
    ExtractionResult,
    InputFormat,
    Section,
    SectionKind,
)

_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n")


class TxtExtractor(Extractor):
    format = InputFormat.TXT
    name = "txt-utf8"
    version = "1.0"

    def extract(self, path: Path, context: ExtractionContext) -> ExtractionResult:
        self.validate_input(path, context)
        # The input size is bounded by the upload limit; the text budget bounds the output.
        check_text_budget(context.input_size, context.limits.max_text_chars * 4)
        data = path.read_bytes()
        try:
            text = data.decode("utf-8-sig", errors="strict")
        except UnicodeDecodeError:
            raise ExtractionFailed("invalid_encoding", "The text is not valid UTF-8.") from None
        check_text_budget(len(text), context.limits.max_text_chars)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        sections = [
            Section(SectionKind.PARAGRAPH, block.strip("\n"))
            for block in _PARAGRAPH_BREAK.split(text)
            if block.strip()
        ]
        if len(sections) > context.limits.max_sections:
            raise ExtractionFailed("output_too_large", "The text has too many paragraphs.")
        return self._result(join_sections(sections), sections, metadata={"encoding": "utf-8"})
