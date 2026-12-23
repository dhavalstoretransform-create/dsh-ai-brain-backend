"""Text normalisation: a conservative, versioned transformation of extracted sections.

The raw text of an extraction is always stored as well; normalisation never replaces it and
never touches the original file. What it does:

* Unicode NFC; no-break and other space separators become a plain space; zero-width space,
  word joiner, BOM and soft hyphen are removed (ZWJ / ZWNJ are kept: they carry meaning in
  several scripts); control characters other than newline are removed.
* Latin typographic ligatures (U+FB00-FB06: ff, fi, fl, ffi, ffl, long-s t, st) are expanded to
  their letters, so "\ufb01nance" is searchable as "finance". Nothing else is folded (no NFKC).
* Hyphens at line ends are kept as extracted, in every format ("infor-\nmation" stays split).
  Rejoining PDF line-break hyphenation is deferred until it has been measured on real
  extractions (Stage 3.8.2 decision D1; see ``app.modules.extraction.hyphenation``).
* Whitespace: runs of spaces collapse, lines are trimmed, at most one blank line between blocks
  (preformatted text keeps its inner spacing).
* Structure is rendered as plain, Markdown-like text: ``#`` headings, ``-`` list items indented
  by nesting level, tables as ``cell | cell`` rows, ``>`` quotes.
* Heading hierarchy is made consistent: levels never jump by more than one, so a document that
  starts at ``h3`` or skips from ``h1`` to ``h4`` gets a usable outline.
* PDF page boundaries are kept: a form feed line separates pages and ``page_spans`` records the
  character range of each page in the normalised text.

HTML entities and character references are decoded exactly once, by the HTML parser; decoding
again here would corrupt text that legitimately contains ``&amp;``.

Bump ``NORMALIZER_VERSION`` whenever the output for the same input changes.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.modules.extraction.types import ExtractionResult, Section, SectionKind

NORMALIZER_VERSION = "1.1"

_REMOVE = dict.fromkeys(map(ord, "\u200b\u2060\ufeff\u00ad\u180e"), None)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_SPACES = re.compile(r"[^\S\n]+")
_BLANKS = re.compile(r"\n{3,}")
_WORD = re.compile(r"\w+", re.UNICODE)
_LIGATURES = {
    0xFB00: "ff",
    0xFB01: "fi",
    0xFB02: "fl",
    0xFB03: "ffi",
    0xFB04: "ffl",
    0xFB05: "st",  # long s + t
    0xFB06: "st",
}


def clean_text(text: str, *, preformatted: bool = False) -> str:
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = text.translate(_REMOVE).translate(_LIGATURES)
    if preformatted:
        text = text.replace("\t", "    ")
        text = _CONTROL.sub("", text)
        return "\n".join(line.rstrip() for line in text.split("\n")).strip("\n")
    text = _CONTROL.sub(" ", text.replace("\t", " "))
    text = "".join(" " if unicodedata.category(ch) == "Zs" else ch for ch in text)
    text = _SPACES.sub(" ", text)
    lines = [line.strip() for line in text.split("\n")]
    return _BLANKS.sub("\n\n", "\n".join(lines)).strip("\n")


def _heading_levels(sections: list[Section]) -> dict[int, int]:
    """Map section index -> consistent heading level (1-6)."""
    levels: dict[int, int] = {}
    stack: list[tuple[int, int]] = []  # (original level, normalised level)
    for index, section in enumerate(sections):
        if section.kind is not SectionKind.HEADING:
            continue
        original = section.level or 1
        while stack and stack[-1][0] >= original:
            stack.pop()
        level = stack[-1][1] + 1 if stack else 1
        level = min(level, 6)
        stack.append((original, level))
        levels[index] = level
    return levels


def _render(section: Section, level: int) -> str:
    kind = section.kind
    if kind is SectionKind.PREFORMATTED:
        return clean_text(section.text, preformatted=True)
    if kind is SectionKind.TABLE and section.rows:
        rows = [" | ".join(clean_text(cell).replace("\n", " ") for cell in row) for row in section.rows]
        return "\n".join(row for row in rows if row.strip(" |"))
    text = clean_text(section.text)
    if not text:
        return ""
    if kind is SectionKind.HEADING:
        return "#" * level + " " + text.replace("\n", " ")
    if kind is SectionKind.LIST_ITEM:
        indent = "  " * max(section.level - 1, 0)
        first, *rest = text.split("\n")
        return "\n".join([f"{indent}- {first}", *(f"{indent}  {line}" for line in rest)])
    if kind is SectionKind.QUOTE:
        return "\n".join(f"> {line}" if line else ">" for line in text.split("\n"))
    return text


@dataclass(slots=True)
class NormalizedText:
    text: str
    normalizer_version: str = NORMALIZER_VERSION
    page_spans: list[dict[str, int]] = field(default_factory=list)
    char_count: int = 0
    word_count: int = 0
    section_count: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "normalizer_version": self.normalizer_version,
            "char_count": self.char_count,
            "word_count": self.word_count,
            "section_count": self.section_count,
            "page_spans": self.page_spans,
        }


def normalize(result: ExtractionResult) -> NormalizedText:
    sections = result.sections
    levels = _heading_levels(sections)
    out: list[str] = []
    length = 0
    spans: list[dict[str, int]] = []
    current_page: int | None = None
    page_start = 0
    count = 0
    for index, section in enumerate(sections):
        block = _render(section, levels.get(index, section.level))
        if not block:
            continue
        if section.page is not None and section.page != current_page:
            if current_page is not None:
                spans.append({"page": current_page, "start": page_start, "end": length})
                out.append("\f\n")
                length += 2
            current_page = section.page
            page_start = length
        out.append(block + "\n\n")
        length += len(block) + 2
        count += 1
    if current_page is not None:
        spans.append({"page": current_page, "start": page_start, "end": length})
    text = "".join(out).rstrip("\n")
    text = text + "\n" if text else ""
    for span in spans:
        span["end"] = min(span["end"], len(text))
    return NormalizedText(
        text=text,
        page_spans=spans,
        char_count=len(text),
        word_count=len(_WORD.findall(text)),
        section_count=count,
    )
