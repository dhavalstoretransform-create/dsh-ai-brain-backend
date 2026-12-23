"""Content quality validation: structured warnings, never a decision.

Each warning is ``{"code", "severity", "message"}`` with severity ``info``, ``warning`` or
``error``. The checks flag content an administrator should look at (empty or very short text,
invalid encoding, heavy repetition, excessive whitespace, an unexpected text/input size ratio,
page errors, OCR required). A clean report does not approve, activate or index anything:
approval stays a separate, explicit ``knowledge.approve`` action.
"""

from collections import Counter
from typing import Any

from app.modules.extraction.normalize import NormalizedText
from app.modules.extraction.types import ExtractionResult, ExtractionStatus

QUALITY_VERSION = "1.0"
MIN_CHARS = 200
MIN_WORDS = 30
MAX_REPLACEMENT_RATIO = 0.001
MAX_DUPLICATE_LINE_RATIO = 0.5
MIN_LINES_FOR_REPETITION = 10
MAX_WHITESPACE_RATIO = 0.6
LOW_YIELD_INPUT_BYTES = 256 * 1024
LOW_YIELD_CHARS_PER_BYTE = 0.002
NEAR_LIMIT_SHARE = 0.9

_MESSAGES = {
    "empty_text": ("error", "No text was extracted."),
    "too_short": ("warning", "Very little text was extracted."),
    "invalid_encoding": ("warning", "Some characters could not be decoded and were replaced."),
    "excessive_repetition": ("warning", "Much of the text repeats the same lines."),
    "excessive_whitespace": ("warning", "The raw text is mostly whitespace."),
    "low_text_yield": ("warning", "The input is large but produced very little text."),
    "near_size_limit": ("warning", "The text is close to the extraction size limit."),
    "ocr_required": ("error", "The document appears to be scanned or image-only; OCR is required."),
    "ocr_required_some_pages": ("warning", "Some pages appear to be scanned images; OCR would be required."),
    "page_text_error": ("warning", "Text could not be read from some pages."),
    "pdf_pages_without_text": ("info", "Some pages contain no extractable text."),
    "main_content_fallback": ("info", "No main content element was found; the page body was used."),
    "main_content_too_small": ("info", "The main content element held little text; the body was used."),
    "html_depth_truncated": ("info", "The page is nested very deeply; deep elements were flattened."),
    "unknown_charset": ("warning", "The declared character set is unknown; UTF-8 was assumed."),
    "robots_noindex": ("info", "The page asks not to be indexed (robots meta tag)."),
    "language_not_english": ("warning", "The content declares a language other than English."),
}


def is_english(language: object) -> bool:
    """True when a declared language tag's primary subtag is English (en, en-GB, EN_us)."""
    primary = str(language).strip().replace("_", "-").split("-", 1)[0]
    return primary.lower() == "en"


def language_warning(language: object) -> dict[str, str] | None:
    """The ``language_not_english`` warning for a declared non-English language, else ``None``.
    A missing declaration is not a warning: most PDFs and plain-text files declare none."""
    if language is None or not str(language).strip() or is_english(language):
        return None
    return _warning("language_not_english")


def _warning(code: str) -> dict[str, str]:
    severity, message = _MESSAGES.get(code, ("info", code.replace("_", " ").capitalize() + "."))
    return {"code": code, "severity": severity, "message": message}


def assess(
    result: ExtractionResult, normalized: NormalizedText, *, input_size: int, max_text_chars: int
) -> dict[str, Any]:
    codes: list[str] = []
    raw = result.raw_text
    text = normalized.text

    if result.status is ExtractionStatus.OCR_REQUIRED:
        codes.append("ocr_required")
    elif not text.strip():
        codes.append("empty_text")
    elif normalized.char_count < MIN_CHARS or normalized.word_count < MIN_WORDS:
        codes.append("too_short")

    replacement_ratio = raw.count("\ufffd") / len(raw) if raw else 0.0
    if "invalid_encoding" in result.warnings or replacement_ratio > MAX_REPLACEMENT_RATIO:
        codes.append("invalid_encoding")

    lines = [line.strip() for line in text.split("\n") if line.strip() and line.strip() != "\f"]
    duplicate_ratio = 0.0
    if len(lines) >= MIN_LINES_FOR_REPETITION:
        counts = Counter(lines)
        duplicate_ratio = sum(n - 1 for n in counts.values()) / len(lines)
        if duplicate_ratio > MAX_DUPLICATE_LINE_RATIO:
            codes.append("excessive_repetition")

    whitespace_ratio = sum(ch.isspace() for ch in raw) / len(raw) if raw else 0.0
    if raw and whitespace_ratio > MAX_WHITESPACE_RATIO:
        codes.append("excessive_whitespace")

    if (
        input_size >= LOW_YIELD_INPUT_BYTES
        and text.strip()
        and len(raw) / input_size < LOW_YIELD_CHARS_PER_BYTE
        and result.status is not ExtractionStatus.OCR_REQUIRED
    ):
        codes.append("low_text_yield")
    if len(raw) >= NEAR_LIMIT_SHARE * max_text_chars:
        codes.append("near_size_limit")

    for code in result.warnings:
        if code not in codes:
            codes.append(code)

    warnings = [_warning(code) for code in codes]
    return {
        "quality_version": QUALITY_VERSION,
        "warnings": warnings,
        "has_errors": any(w["severity"] == "error" for w in warnings),
        "char_count": normalized.char_count,
        "word_count": normalized.word_count,
        "replacement_ratio": round(replacement_ratio, 6),
        "duplicate_line_ratio": round(duplicate_ratio, 4),
        "whitespace_ratio": round(whitespace_ratio, 4),
    }
