"""Stage 3.5 extractors: TXT, HTML, PDF and DOCX, valid and malicious inputs (no network)."""

from pathlib import Path

import pytest

from app.modules.extraction.extractors import extractor_versions, get_extractor
from app.modules.extraction.extractors.docx import DocxExtractor
from app.modules.extraction.extractors.html import HtmlExtractor, decode_html
from app.modules.extraction.extractors.pdf import PdfExtractor
from app.modules.extraction.extractors.txt import TxtExtractor
from app.modules.extraction.hyphenation import measure
from app.modules.extraction.normalize import normalize
from app.modules.extraction.types import (
    ExtractionFailed,
    ExtractionLimits,
    ExtractionStatus,
    InputFormat,
    SectionKind,
)
from tests.extraction_files import (
    build_docx,
    build_pdf,
    context,
    docx_billion_laughs,
    docx_with_doctype,
    docx_zip_bomb,
    encrypt_pdf,
    rewrite_zip,
    write,
)

HTML = "text/html; charset=utf-8"


def run(tmp_path: Path, data: bytes, fmt: InputFormat, **kwargs):
    path = write(tmp_path, f"input.{fmt.value}", data)
    return get_extractor(fmt).extract(path, context(data, fmt, **kwargs))


def failure(tmp_path: Path, data: bytes, fmt: InputFormat, **kwargs) -> str:
    with pytest.raises(ExtractionFailed) as caught:
        run(tmp_path, data, fmt, **kwargs)
    return caught.value.code


# --- Registry and interface -----------------------------------------------------------------------


def test_registry_returns_one_extractor_per_format() -> None:
    assert isinstance(get_extractor("txt"), TxtExtractor)
    assert isinstance(get_extractor(InputFormat.HTML), HtmlExtractor)
    assert isinstance(get_extractor("pdf"), PdfExtractor)
    assert isinstance(get_extractor("docx"), DocxExtractor)
    assert set(extractor_versions()) == {"html", "pdf", "docx", "txt"}


def test_registry_rejects_unsupported_formats() -> None:
    with pytest.raises(ExtractionFailed) as caught:
        get_extractor("exe")
    assert caught.value.code == "unsupported_format"


def test_result_report_and_metadata_are_consistent(tmp_path: Path) -> None:
    extractor = get_extractor("txt")
    data = b"Para one.\n\nPara two."
    result = extractor.extract(write(tmp_path, "a.txt", data), context(data, InputFormat.TXT))
    report = extractor.get_extraction_report(result)
    assert report["extractor"] == "txt" and report["extractor_version"] == extractor.version
    assert report["sections"] == {"paragraph": 2}
    assert report["raw_chars"] == len(result.raw_text)
    assert extractor.get_metadata(result) == {"encoding": "utf-8"}
    assert "Para one" not in str(report)  # the report never carries text


def test_validate_input_rejects_empty_and_size_mismatch(tmp_path: Path) -> None:
    assert failure(tmp_path, b"", InputFormat.TXT) == "empty_input"
    path = write(tmp_path, "a.txt", b"hello")
    ctx = context(b"hello!", InputFormat.TXT)  # recorded size differs from the file
    with pytest.raises(ExtractionFailed) as caught:
        TxtExtractor().extract(path, ctx)
    assert caught.value.code == "input_size_mismatch"


# --- TXT -------------------------------------------------------------------------------------------


def test_txt_keeps_paragraphs_and_normalises_line_endings(tmp_path: Path) -> None:
    result = run(tmp_path, b"\xef\xbb\xbfLine one\r\nLine two\r\n\r\n\r\nSecond para\rend", InputFormat.TXT)
    assert [s.text for s in result.sections] == ["Line one\nLine two", "Second para\nend"]
    assert "\r" not in result.raw_text and "\ufeff" not in result.raw_text
    assert result.status is ExtractionStatus.SUCCEEDED


@pytest.mark.parametrize("data", [b"caf\xe9", b"\xff\xfeh\x00i\x00", b"ok \xc3\x28 bad", b"\xed\xa0\x80"])
def test_txt_rejects_invalid_utf8_explicitly(tmp_path: Path, data: bytes) -> None:
    assert failure(tmp_path, data, InputFormat.TXT) == "invalid_encoding"


def test_txt_enforces_the_text_budget(tmp_path: Path) -> None:
    limits = ExtractionLimits(max_text_chars=10)
    assert failure(tmp_path, b"x" * 50, InputFormat.TXT, limits=limits) == "output_too_large"


def test_txt_whitespace_only_is_empty(tmp_path: Path) -> None:
    result = run(tmp_path, b"   \n\n\t\n", InputFormat.TXT)
    assert result.sections == []


# --- HTML ------------------------------------------------------------------------------------------

PAGE = b"""<!DOCTYPE html>
<html lang="en-GB"><head>
<title>Coaching &amp; Growth</title>
<meta name="description" content="About coaching">
<meta name="author" content="Dr. Example">
<meta property="article:published_time" content="2025-03-04T10:00:00Z">
<link rel="canonical" href="/guide">
<style>body { color: red }</style>
<script>document.write("SCRIPT-TEXT")</script>
</head><body>
<header><a href="/">Site</a></header>
<nav><ul><li>Home</li><li>Menu-Item</li></ul></nav>
<main>
  <h1>Main Title</h1>
  <p>First <b>bold</b> paragraph with &copy; and &amp;amp; literal.</p>
  <h3>Sub heading</h3>
  <ul><li>One<ul><li>Nested</li></ul></li><li>Two</li></ul>
  <table><caption>Prices</caption><tr><th>Plan</th><th>Cost</th></tr><tr><td>Basic</td><td>10</td></tr></table>
  <pre>  code   kept
    indented</pre>
  <blockquote><p>Quoted words</p></blockquote>
  <div hidden>HIDDEN-TEXT</div>
  <p style="display: none">INVISIBLE-TEXT</p>
  <span aria-hidden="true">ARIA-HIDDEN</span>
  <noscript>NOSCRIPT-TEXT</noscript>
  <iframe src="https://evil.example/">IFRAME-TEXT</iframe>
  <img src="x" onerror="alert('IMG-XSS')">
  <form><input value="INPUT-TEXT"><button>BUTTON-TEXT</button></form>
  <p>Line<br>break</p>
</main>
<aside>Related-Aside</aside>
<footer>Copyright-Footer</footer>
</body></html>"""


def test_html_extracts_main_content_structure(tmp_path: Path) -> None:
    result = run(tmp_path, PAGE, InputFormat.HTML, content_type=HTML, source_url="https://example.com/a/b")
    kinds = [(s.kind, s.text) for s in result.sections]
    assert (SectionKind.HEADING, "Main Title") in kinds
    assert (SectionKind.PARAGRAPH, "First bold paragraph with © and &amp; literal.") in kinds
    assert (SectionKind.LIST_ITEM, "One") in kinds
    nested = next(s for s in result.sections if s.text == "Nested")
    assert nested.kind is SectionKind.LIST_ITEM and nested.level == 2
    table = next(s for s in result.sections if s.kind is SectionKind.TABLE)
    assert table.rows == [["Plan", "Cost"], ["Basic", "10"]]
    assert (SectionKind.PARAGRAPH, "Prices") in kinds
    pre = next(s for s in result.sections if s.kind is SectionKind.PREFORMATTED)
    assert pre.text == "  code   kept\n    indented"
    assert (SectionKind.QUOTE, "Quoted words") in kinds
    assert (SectionKind.PARAGRAPH, "Line\nbreak") in kinds
    assert result.metadata["content_strategy"] == "main"


@pytest.mark.parametrize(
    "marker",
    [
        "SCRIPT-TEXT",
        "color: red",
        "HIDDEN-TEXT",
        "INVISIBLE-TEXT",
        "ARIA-HIDDEN",
        "NOSCRIPT-TEXT",
        "IFRAME-TEXT",
        "IMG-XSS",
        "INPUT-TEXT",
        "BUTTON-TEXT",
        "Menu-Item",
        "Related-Aside",
        "Copyright-Footer",
    ],
)
def test_html_never_includes_scripts_hidden_or_non_content(tmp_path: Path, marker: str) -> None:
    result = run(tmp_path, PAGE, InputFormat.HTML, content_type=HTML)
    assert marker not in result.raw_text


def test_html_metadata(tmp_path: Path) -> None:
    result = run(
        tmp_path,
        PAGE,
        InputFormat.HTML,
        content_type=HTML,
        source_url="https://example.com/a/b",
        headers={"last-modified": "Tue, 04 Mar 2025 10:00:00 GMT", "etag": '"abc"', "content-type": HTML},
    )
    meta = result.metadata
    assert meta["title"] == "Coaching & Growth"
    assert meta["description"] == "About coaching"
    assert meta["author"] == "Dr. Example"
    assert meta["published_at"] == "2025-03-04T10:00:00+00:00"
    assert meta["language"] == "en-gb"
    assert meta["canonical_url"] == "https://example.com/guide"
    assert meta["source_url"] == "https://example.com/a/b"
    assert meta["http"]["etag"] == '"abc"'
    assert meta["charset"] == "utf-8"


def test_html_unreliable_dates_and_languages_are_dropped(tmp_path: Path) -> None:
    page = (
        b'<html lang="not a language!"><head><meta name="date" content="last tuesday">'
        b'<meta name="author" content="https://evil.example/profile"></head>'
        b"<body><main><p>Text body here.</p></main></body></html>"
    )
    meta = run(tmp_path, page, InputFormat.HTML, content_type=HTML).metadata
    assert "published_at" not in meta and "language" not in meta and "author" not in meta


def test_html_language_falls_back_to_content_language(tmp_path: Path) -> None:
    page = b"<html><body><p>Bonjour</p></body></html>"
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML, headers={"content-language": "fr, en"})
    assert result.metadata["language"] == "fr"


def test_html_non_content_removal_is_reported_not_silent(tmp_path: Path) -> None:
    page = b"<html><body><nav>Menu one two three</nav><p>Body text</p><footer>Foot</footer></body></html>"
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML)
    assert result.raw_text.strip() == "Body text"
    assert result.metadata["removed_elements"] == 2
    assert result.metadata["discarded_chars"] == len("Menu one two three") + len("Foot")
    assert "main_content_fallback" in result.warnings


def test_html_keeps_header_and_footer_inside_article(tmp_path: Path) -> None:
    page = (
        b"<html><body><article><header><h1>Post</h1></header><p>Content</p>"
        b"<footer>Written by the author</footer></article></body></html>"
    )
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML)
    assert [s.text for s in result.sections] == ["Post", "Content", "Written by the author"]
    assert result.metadata["content_strategy"] == "article"


def test_html_tiny_main_falls_back_to_body(tmp_path: Path) -> None:
    body = b"<p>" + b"Real content sentence. " * 40 + b"</p>"
    page = b"<html><body><main><p>Hi</p></main>" + body + b"</body></html>"
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML)
    assert "Real content sentence." in result.raw_text and "Hi" in result.raw_text
    assert "main_content_too_small" in result.warnings


def test_html_entities_are_decoded_exactly_once(tmp_path: Path) -> None:
    page = b"<p>&lt;script&gt;alert(1)&lt;/script&gt; &amp;lt; &#x41;&#66; &nbsp;x</p>"
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML)
    assert result.sections[0].text == "<script>alert(1)</script> &lt; AB x"


def test_html_rejects_non_html_content_type(tmp_path: Path) -> None:
    code = failure(tmp_path, b"<p>x</p>", InputFormat.HTML, content_type="application/xhtml+xml")
    assert code == "unsupported_content_type"
    assert failure(tmp_path, b"<p>x</p>", InputFormat.HTML, content_type=None) == "unsupported_content_type"


def test_html_node_limit(tmp_path: Path) -> None:
    page = b"<div>" + b"<span>x</span>" * 2000 + b"</div>"
    limits = ExtractionLimits(max_html_nodes=500)
    assert failure(tmp_path, page, InputFormat.HTML, content_type=HTML, limits=limits) == "html_too_complex"


def test_html_deep_nesting_is_flattened_without_recursion_errors(tmp_path: Path) -> None:
    page = b"<div>" * 5000 + b"deep text" + b"</div>" * 5000
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML)
    assert "deep text" in result.raw_text
    assert "html_depth_truncated" in result.warnings


def test_html_charset_from_meta_and_header(tmp_path: Path) -> None:
    page = b'<html><head><meta charset="iso-8859-1"></head><body><p>caf\xe9</p></body></html>'
    assert run(tmp_path, page, InputFormat.HTML, content_type="text/html").sections[0].text == "café"
    page = b"<p>\xe9t\xe9</p>"
    result = run(tmp_path, page, InputFormat.HTML, content_type="text/html; charset=windows-1252")
    assert result.sections[0].text == "été"


def test_html_invalid_bytes_are_replaced_and_flagged(tmp_path: Path) -> None:
    result = run(tmp_path, b"<p>ok \xff\xfe bytes</p>", InputFormat.HTML, content_type=HTML)
    assert "\ufffd" in result.raw_text
    assert "invalid_encoding" in result.warnings


def test_html_unknown_and_utf7_charsets_fall_back_to_utf8() -> None:
    text, charset, warnings = decode_html(b"<p>hi</p>", "text/html; charset=x-made-up")
    assert (text, charset, warnings) == ("<p>hi</p>", "utf-8", ["unknown_charset"])
    _, charset, warnings = decode_html(b"+ADw-script+AD4-", "text/html; charset=utf-7")
    assert charset == "utf-8" and "unknown_charset" in warnings


@pytest.mark.parametrize("charset", ["rot13", "base64", "hex", "zlib", "bz2", "uu", "quopri"])
def test_html_non_text_codecs_are_treated_as_unknown(tmp_path: Path, charset: str) -> None:
    """Regression: Python codecs that are not text encodings used to crash decoding (the job
    was then retried as an extractor crash). They now fall back to UTF-8 with a warning."""
    page = f'<html><head><meta charset="{charset}"></head><body><p>Hello world</p></body></html>'.encode()
    text, used, warnings = decode_html(page, None)
    assert used == "utf-8" and "unknown_charset" in warnings and "Hello world" in text
    _, used, warnings = decode_html(b"<p>hi</p>", f"text/html; charset={charset}")
    assert used == "utf-8" and warnings == ["unknown_charset"]
    result = run(tmp_path, page, InputFormat.HTML, content_type="text/html")  # meta charset applies
    assert result.status is ExtractionStatus.SUCCEEDED and "unknown_charset" in result.warnings


def test_html_empty_page_is_empty(tmp_path: Path) -> None:
    result = run(
        tmp_path, b"<html><body><script>x()</script></body></html>", InputFormat.HTML, content_type=HTML
    )
    assert result.status is ExtractionStatus.EMPTY


def test_html_robots_noindex_is_reported(tmp_path: Path) -> None:
    page = b'<html><head><meta name="robots" content="noindex, nofollow"></head><body><p>x</p></body></html>'
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML)
    assert result.metadata["robots_meta"] == "noindex, nofollow"
    assert "robots_noindex" in result.warnings


def test_html_layout_tables_are_read_as_containers(tmp_path: Path) -> None:
    page = b"<table><tr><td><h2>Inside</h2><p>Paragraph in layout table</p></td></tr></table>"
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML)
    assert [(s.kind, s.text) for s in result.sections] == [
        (SectionKind.HEADING, "Inside"),
        (SectionKind.PARAGRAPH, "Paragraph in layout table"),
    ]


def test_html_malformed_markup_is_tolerated(tmp_path: Path) -> None:
    page = b"<p>one<p>two</div></span><li>three<td>four</table><p>five"
    result = run(tmp_path, page, InputFormat.HTML, content_type=HTML)
    for word in ("one", "two", "three", "four", "five"):
        assert word in result.raw_text


# --- PDF -------------------------------------------------------------------------------------------


def test_pdf_extracts_pages_in_order_with_boundaries(tmp_path: Path) -> None:
    data = build_pdf(
        ["First page line\nsecond line", "Second page text here"], title="Guide", author="Author"
    )
    result = run(tmp_path, data, InputFormat.PDF)
    assert result.status is ExtractionStatus.SUCCEEDED
    assert result.page_count == 2
    assert [s.page for s in result.sections] == [1, 2]
    assert result.sections[0].text == "First page line\nsecond line"
    assert "\f" in result.raw_text
    assert result.metadata["title"] == "Guide" and result.metadata["author"] == "Author"
    assert result.metadata["page_count"] == 2


def test_real_pdf_extraction_keeps_line_break_hyphens_and_can_be_measured(tmp_path: Path) -> None:
    """Stage 3.8.2 D1: a PDF line break after a hyphen survives extraction and normalisation."""
    data = build_pdf(["The infor-\nmation and the well-\nknown figure"])
    result = run(tmp_path, data, InputFormat.PDF)
    text = normalize(result).text
    assert "infor-\nmation" in text and "well-\nknown" in text
    stats = measure(text)
    assert (stats.candidates, stats.lower_lower) == (2, 2)


def test_pdf_blank_document_is_empty(tmp_path: Path) -> None:
    result = run(tmp_path, build_pdf([None, None]), InputFormat.PDF)
    assert result.status is ExtractionStatus.EMPTY
    assert result.metadata["empty_pages"] == 2


def test_pdf_image_only_requires_ocr(tmp_path: Path) -> None:
    data = build_pdf([None, None, None], image_pages=frozenset({0, 1, 2}))
    result = run(tmp_path, data, InputFormat.PDF)
    assert result.status is ExtractionStatus.OCR_REQUIRED
    assert "ocr_required" in result.warnings
    assert result.metadata["image_only_pages"] == [1, 2, 3]


def test_pdf_partly_scanned_is_flagged(tmp_path: Path) -> None:
    data = build_pdf(
        ["A page with plenty of real text on it.", None, "More real text on page three."],
        image_pages=frozenset({1}),
    )
    result = run(tmp_path, data, InputFormat.PDF)
    assert result.status is ExtractionStatus.SUCCEEDED
    assert "ocr_required_some_pages" in result.warnings


def test_pdf_page_limit_is_enforced_before_parsing(tmp_path: Path) -> None:
    data = build_pdf(["p"] * 6)
    code = failure(tmp_path, data, InputFormat.PDF, limits=ExtractionLimits(max_pdf_pages=5))
    assert code == "too_many_pages"


def test_pdf_with_user_password_is_refused(tmp_path: Path) -> None:
    data = encrypt_pdf(build_pdf(["secret"]), user_password="pw")
    assert failure(tmp_path, data, InputFormat.PDF) == "encrypted"


def test_pdf_with_owner_password_only_is_read(tmp_path: Path) -> None:
    data = encrypt_pdf(build_pdf(["readable text"]), user_password="")
    assert run(tmp_path, data, InputFormat.PDF).sections[0].text == "readable text"


@pytest.mark.parametrize(
    "data",
    [
        b"%PDF-1.7\nthis is not a pdf at all\n%%EOF",
        b"%PDF-1.7\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF",
        build_pdf(["ok"])[:200],
    ],
)
def test_malformed_pdfs_fail_cleanly(tmp_path: Path, data: bytes) -> None:
    assert failure(tmp_path, data, InputFormat.PDF) == "malformed_pdf"


def test_non_pdf_bytes_are_refused(tmp_path: Path) -> None:
    assert failure(tmp_path, b"MZ\x90\x00 not a pdf", InputFormat.PDF) == "malformed_pdf"


def test_pdf_active_content_is_never_executed(tmp_path: Path) -> None:
    data = build_pdf(["Visible text"]).replace(
        b"/Type /Catalog", b"/Type /Catalog /OpenAction << /S /JavaScript /JS (app.alert(1)) >>"
    )
    # The cross-reference offsets are now off; pypdf (strict=False) recovers and still only reads text.
    result = run(tmp_path, data, InputFormat.PDF)
    assert "app.alert" not in result.raw_text


# --- DOCX ------------------------------------------------------------------------------------------


def test_docx_extracts_headings_lists_tables_in_order(tmp_path: Path) -> None:
    result = run(tmp_path, build_docx(), InputFormat.DOCX)
    got = [(s.kind, s.text, s.level) for s in result.sections]
    assert got == [
        (SectionKind.HEADING, "Coaching Guide", 1),
        (SectionKind.PARAGRAPH, "An introduction paragraph about coaching.", 0),
        (SectionKind.HEADING, "Section One", 1),
        (SectionKind.LIST_ITEM, "First bullet", 1),
        (SectionKind.LIST_ITEM, "Second bullet", 1),
        (SectionKind.HEADING, "Deep Section", 3),
        (SectionKind.QUOTE, "A wise saying.", 0),
        (SectionKind.TABLE, "Name | Value\nAlpha | 1", 0),
        (SectionKind.PARAGRAPH, "Closing paragraph.", 0),
    ]
    assert result.sections[7].rows == [["Name", "Value"], ["Alpha", "1"]]
    assert result.metadata["title"] == "Coaching Guide"
    assert result.metadata["author"] == "Test Author"
    assert result.metadata["tables"] == 1


@pytest.mark.parametrize(
    ("builder", "code"),
    [
        (docx_with_doctype, "xml_doctype"),
        (docx_billion_laughs, "xml_doctype"),
        (docx_zip_bomb, "archive_limits"),
        (lambda: rewrite_zip(build_docx(), add={"word/vbaProject.bin": b"macro"}), "macro"),
        (
            lambda: rewrite_zip(build_docx(), add={"word/embeddings/oleObject1.bin": b"ole"}),
            "unexpected_content",
        ),
        (lambda: rewrite_zip(build_docx(), add={"word/payload.exe": b"MZ"}), "unexpected_content"),
        (lambda: rewrite_zip(build_docx(), add={"../evil.xml": b"<x/>"}), "unsafe_archive"),
        (lambda: rewrite_zip(build_docx(), add={"C:/evil.xml": b"<x/>"}), "unsafe_archive"),
        (lambda: rewrite_zip(build_docx(), drop=frozenset({"word/document.xml"})), "malformed_docx"),
        (
            lambda: rewrite_zip(build_docx(), replace={"word/document.xml": b"<w:document><unclosed>"}),
            "malformed_docx",
        ),
        (lambda: b"PK\x03\x04" + b"\x00" * 100, "malformed_docx"),
        (lambda: b"not a zip at all", "malformed_docx"),
    ],
)
def test_malicious_or_malformed_docx_is_rejected(tmp_path: Path, builder, code: str) -> None:
    assert failure(tmp_path, builder(), InputFormat.DOCX) == code


def test_docx_with_too_many_parts_is_rejected(tmp_path: Path) -> None:
    data = rewrite_zip(build_docx(), add={f"customXml/item{i}.txt": b"x" for i in range(2001)})
    assert failure(tmp_path, data, InputFormat.DOCX) == "archive_limits"


def test_docx_encrypted_member_is_rejected(tmp_path: Path) -> None:
    data = bytearray(build_docx())
    # Set the "encrypted" flag bit (general purpose flags, offset 8) in every central directory entry.
    position = 0
    while (position := data.find(b"PK\x01\x02", position)) != -1:
        data[position + 8] |= 0x01
        position += 4
    assert failure(tmp_path, bytes(data), InputFormat.DOCX) == "encrypted"


def test_docx_text_budget(tmp_path: Path) -> None:
    code = failure(tmp_path, build_docx(), InputFormat.DOCX, limits=ExtractionLimits(max_text_chars=20))
    assert code == "output_too_large"
