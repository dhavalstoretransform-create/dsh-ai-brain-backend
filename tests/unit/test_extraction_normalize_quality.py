"""Stage 3.5 normalisation (conservative, versioned) and quality validation (warnings only)."""

from app.modules.extraction.hyphenation import measure
from app.modules.extraction.normalize import NORMALIZER_VERSION, clean_text, normalize
from app.modules.extraction.quality import assess, is_english, language_warning
from app.modules.extraction.types import ExtractionResult, ExtractionStatus, Section, SectionKind


def result(sections: list[Section], raw: str | None = None, **kwargs) -> ExtractionResult:
    raw_text = raw if raw is not None else "\n\n".join(s.text for s in sections)
    return ExtractionResult(
        extractor="txt", extractor_version="1.0", engine="t", raw_text=raw_text, sections=sections, **kwargs
    )


def para(text: str, **kwargs) -> Section:
    return Section(SectionKind.PARAGRAPH, text, **kwargs)


# --- clean_text -------------------------------------------------------------------------------------


def test_clean_text_unicode_and_whitespace() -> None:
    decomposed = "Cafe\u0301"  # e + combining acute
    assert clean_text(decomposed) == "Café"  # NFC
    assert clean_text("a\u00a0b\u2003c") == "a b c"  # no-break and em spaces
    assert clean_text("in\u00advisible zero\u200bwidth\ufeff") == "invisible zerowidth"
    assert clean_text("keep\u200dzwj and \u200cznwj") == "keep\u200dzwj and \u200cznwj"
    assert clean_text("bell\x07 and \x1bescape") == "bell and escape"
    assert clean_text("  many    spaces \t tabs  \r\n\r\n\r\n\r\nnext  ") == "many spaces tabs\n\nnext"


def test_clean_text_preformatted_keeps_inner_spacing() -> None:
    assert clean_text("\n  a    b\t\n    c   \n", preformatted=True) == "  a    b\n    c"


# --- normalize ---------------------------------------------------------------------------------------


def test_normalize_renders_structure() -> None:
    sections = [
        Section(SectionKind.HEADING, "Title", level=1),
        para("Intro  text."),
        Section(SectionKind.LIST_ITEM, "one", level=1),
        Section(SectionKind.LIST_ITEM, "nested", level=2),
        Section(SectionKind.QUOTE, "quoted\nlines"),
        Section(SectionKind.TABLE, "a | b", rows=[["a", " b "], ["c", "d"]]),
        Section(SectionKind.PREFORMATTED, "  x  = 1"),
    ]
    text = normalize(result(sections)).text
    assert text == (
        "# Title\n\nIntro text.\n\n- one\n\n  - nested\n\n> quoted\n> lines\n\na | b\nc | d\n\n  x  = 1\n"
    )


def test_normalize_makes_heading_hierarchy_consistent() -> None:
    sections = [
        Section(SectionKind.HEADING, "Starts deep", level=3),
        Section(SectionKind.HEADING, "Skips", level=6),
        Section(SectionKind.HEADING, "Back", level=2),
        Section(SectionKind.HEADING, "Child", level=4),
        Section(SectionKind.HEADING, "Top", level=1),
    ]
    lines = [line for line in normalize(result(sections)).text.split("\n") if line]
    assert lines == ["# Starts deep", "## Skips", "# Back", "## Child", "# Top"]


def test_normalize_keeps_page_boundaries_and_spans() -> None:
    sections = [para("page one", page=1), para("still one", page=1), para("page two", page=2)]
    normalized = normalize(result(sections, page_count=2))
    assert normalized.text == "page one\n\nstill one\n\n\f\npage two\n"
    first, second = normalized.page_spans
    assert normalized.text[first["start"] : first["end"]].strip() == "page one\n\nstill one"
    assert normalized.text[second["start"] : second["end"]].strip() == "page two"
    assert (first["page"], second["page"]) == (1, 2)


def test_normalize_counts_and_version() -> None:
    normalized = normalize(result([para("Hello wonderful world")]))
    assert normalized.word_count == 3
    assert normalized.char_count == len(normalized.text)
    assert normalized.summary()["normalizer_version"] == NORMALIZER_VERSION


def test_normalize_does_not_decode_entities_again() -> None:
    assert normalize(result([para("AT&amp;T &lt;b&gt;")])).text == "AT&amp;T &lt;b&gt;\n"


def test_clean_text_expands_latin_ligatures_only() -> None:
    assert clean_text("\ufb01nance \ufb02ow e\ufb00ort o\ufb03ce ba\ufb04e \ufb05op \ufb06ar") == (
        "finance flow effort office baffle stop star"
    )
    assert clean_text("\ufb01x", preformatted=True) == "fix"
    assert (
        clean_text("x\u00b2 \u2460") == "x\u00b2 \u2460"
    )  # no NFKC folding of other compatibility characters


def pdf(sections: list[Section]) -> ExtractionResult:
    return ExtractionResult(
        extractor="pdf",
        extractor_version="1.0",
        engine="t",
        raw_text="\n\n".join(s.text for s in sections),
        sections=sections,
    )


HYPHENATED = "the infor-\nmation was well-\nknown\nAnglo-\nSaxon COVID-\n19 and self-aware\nend-\n"


def test_normalize_keeps_line_break_hyphens_in_pdfs_and_other_formats() -> None:
    """Stage 3.8.2 D1: no rejoining until the measurement has been reviewed."""
    expected = "the infor-\nmation was well-\nknown\nAnglo-\nSaxon COVID-\n19 and self-aware\nend-\n"
    assert normalize(pdf([para(HYPHENATED)])).text == expected
    assert normalize(result([para(HYPHENATED)])).text == expected


def test_hyphenation_measurement_classifies_candidates_without_text() -> None:
    text = (
        "Line-break infor-\nmation and information again.\n"  # joined form elsewhere
        "A well-\nknown and well-known idea.\n"  # hyphenated form elsewhere
        "Some exam-\nple words.\n"  # no evidence
        "The Anglo-\nSaxon and COVID-\n19 cases.\n"  # capitalised; digit is not a candidate
    )
    stats = measure(text)
    assert stats.as_dict() == {
        "line_count": 9,
        "candidates": 4,
        "lower_lower": 3,
        "capitalised_continuation": 1,
        "joined_elsewhere": 1,
        "hyphenated_elsewhere": 1,
        "both": 0,
        "no_evidence": 1,
    }
    assert all(isinstance(v, int) for v in stats.as_dict().values())  # counts only, never words
    assert measure("").candidates == 0 and measure("no hyphens here").line_count == 1
    total = measure(text)
    total.add(measure(text))
    assert total.candidates == 8


def test_normalizer_version_was_bumped_for_ligature_expansion() -> None:
    assert NORMALIZER_VERSION == "1.1"


def test_normalize_empty() -> None:
    normalized = normalize(result([]))
    assert normalized.text == "" and normalized.char_count == 0


# --- quality ----------------------------------------------------------------------------------------


def codes(report: dict) -> list[str]:
    return [w["code"] for w in report["warnings"]]


def check(res: ExtractionResult, *, input_size: int = 1000, max_chars: int = 10_000_000) -> dict:
    return assess(res, normalize(res), input_size=input_size, max_text_chars=max_chars)


GOOD = " ".join(f"word{i}" for i in range(120))


def test_quality_clean_text_has_no_warnings() -> None:
    report = check(result([para(GOOD)]))
    assert report["warnings"] == [] and report["has_errors"] is False
    assert report["word_count"] == 120


def test_quality_empty_and_short() -> None:
    assert codes(check(result([]))) == ["empty_text"]
    assert check(result([]))["has_errors"] is True
    assert codes(check(result([para("Just a few words.")]))) == ["too_short"]


def test_quality_invalid_encoding() -> None:
    assert "invalid_encoding" in codes(check(result([para(GOOD + " \ufffd\ufffd\ufffd")])))
    flagged = result([para(GOOD)], warnings=["invalid_encoding"])
    assert "invalid_encoding" in codes(check(flagged))


def test_quality_repetition() -> None:
    lines = "\n".join(["Same boilerplate line"] * 30 + [GOOD])
    assert "excessive_repetition" in codes(check(result([para(lines)])))


def test_quality_whitespace() -> None:
    res = result([para(GOOD)], raw=GOOD + " " * 5000)
    assert "excessive_whitespace" in codes(check(res))


def test_quality_size_checks() -> None:
    assert "low_text_yield" in codes(check(result([para(GOOD)]), input_size=5_000_000))
    assert "near_size_limit" in codes(check(result([para(GOOD)]), max_chars=len(GOOD)))


def test_quality_ocr_required_and_extractor_warnings_are_passed_on() -> None:
    res = result([], status=ExtractionStatus.OCR_REQUIRED, warnings=["ocr_required"])
    report = check(res)
    assert codes(report) == ["ocr_required"]
    assert report["warnings"][0]["severity"] == "error"
    res = result([para(GOOD)], warnings=["main_content_fallback", "something_new"])
    report = check(res)
    assert codes(report) == ["main_content_fallback", "something_new"]
    assert {w["severity"] for w in report["warnings"]} == {"info"}


def test_quality_report_never_contains_text() -> None:
    report = check(result([para(GOOD + " SECRET-PHRASE")]))
    assert "SECRET-PHRASE" not in str(report)


def test_language_warning_only_for_declared_non_english_content() -> None:
    for tag in ("en", "en-GB", "EN-us", "en_US", " en "):
        assert is_english(tag) and language_warning(tag) is None
    for tag in (None, "", "  "):
        assert language_warning(tag) is None  # no declaration: nothing to warn about
    for tag in ("fr", "ar", "de-DE", "eng-x", "english"):
        warning = language_warning(tag)
        assert warning is not None and warning["code"] == "language_not_english"
        assert warning == {
            "code": "language_not_english",
            "severity": "warning",
            "message": "The content declares a language other than English.",
        }  # a fixed message: the declared value is never echoed into the report
