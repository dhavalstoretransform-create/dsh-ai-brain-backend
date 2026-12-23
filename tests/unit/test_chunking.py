"""Stage 3.6 chunking: tokenizer, configuration, sentence splitting and the structure chunker.

Pure logic: no database, no network (the tokenizer vocabulary is bundled).
"""

import hashlib
import itertools
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.modules.chunking.chunker import (
    PAGE_BREAK,
    ChunkingFailed,
    ChunkPlan,
    StructureChunker,
    embedding_input,
    sections_from_metadata,
    txt_headings,
)
from app.modules.chunking.config import STRATEGY, STRATEGY_VERSION, ChunkingConfig
from app.modules.chunking.sentences import sentence_ranges
from app.modules.chunking.tokenizer import _DATA, _EXPECTED_SHA256, TOKENIZER_NAME, get_tokenizer
from app.modules.extraction.extractors import get_extractor
from app.modules.extraction.normalize import normalize
from app.modules.extraction.types import InputFormat, Section, SectionKind
from app.modules.knowledge.constants import ChunkType
from tests.extraction_files import build_docx, build_pdf, context
from tests.unit.test_config import make as make_settings

TOK = get_tokenizer()
# Small sizes keep the fixtures short while exercising every rule.
SMALL = ChunkingConfig(
    target_tokens=60,
    max_tokens=80,
    min_tokens=20,
    overlap_tokens=10,
    max_overlap_ratio=0.2,
    parent_max_tokens=400,
)

# Overlap budget large enough for one whole sentence (overlap is sentence-aligned).
OVERLAP = ChunkingConfig(
    target_tokens=60,
    max_tokens=80,
    min_tokens=30,
    overlap_tokens=20,
    max_overlap_ratio=0.3,
    parent_max_tokens=400,
)


def sentence(i: int) -> str:
    return f"Sentence {i} explains one coaching practice for the reader."


def paragraph(start: int, count: int) -> str:
    return " ".join(sentence(i) for i in range(start, start + count))


def h(text: str, level: int = 1, page: int | None = None) -> Section:
    return Section(SectionKind.HEADING, text, level=level, page=page)


def p(text: str, page: int | None = None) -> Section:
    return Section(SectionKind.PARAGRAPH, text, page=page)


def plan(
    sections: list[Section], fmt: InputFormat = InputFormat.HTML, config: ChunkingConfig = SMALL
) -> ChunkPlan:
    """Plan with the normaliser's own text, so offsets are expected to be reliable."""
    from app.modules.chunking.chunker import build_blocks

    promoted = txt_headings(sections) if fmt is InputFormat.TXT else {}
    text, _ = build_blocks(sections, promoted)
    result = StructureChunker(config, TOK).plan(sections, fmt, text)
    check_invariants(result, text, config)
    return result


def check_invariants(result: ChunkPlan, text: str, config: ChunkingConfig) -> None:
    for i, chunk in enumerate(result.chunks):
        assert chunk.index == i
        assert chunk.content.strip()
        assert PAGE_BREAK not in chunk.content
        assert chunk.content_hash == hashlib.sha256(chunk.content.encode()).hexdigest()
        assert chunk.token_count == TOK.count(chunk.content)  # exact, re-counted
        if chunk.chunk_type is ChunkType.SECTION:
            assert chunk.parent_index is None and chunk.metadata["embed"] is False
            assert chunk.token_count <= config.parent_max_tokens
        else:
            assert chunk.token_count <= config.max_tokens
            if chunk.parent_index is not None:
                assert result.chunks[chunk.parent_index].chunk_type is ChunkType.SECTION
        if chunk.page_start is not None:
            assert chunk.page_end is not None and 1 <= chunk.page_start <= chunk.page_end
        if result.offsets_reliable:
            assert chunk.char_start is not None and chunk.char_end is not None
            body = text[chunk.char_start : chunk.char_end].replace(PAGE_BREAK, "")
            if chunk.metadata.get("table_header_repeated"):
                assert chunk.content.endswith(body)
            else:
                assert chunk.content == body
        else:
            assert chunk.char_start is None and chunk.char_end is None


def covered(result: ChunkPlan, text: str) -> str:
    """Every non-whitespace character outside headings must be in at least one embeddable chunk."""
    marks = [False] * len(text)
    for chunk in result.embeddable:
        for i in range(chunk.char_start or 0, chunk.char_end or 0):
            marks[i] = True
    return "".join(ch for ch, m in zip(text, marks, strict=True) if not m and not ch.isspace())


# --- tokenizer ------------------------------------------------------------------------------------


def test_bundled_vocabulary_is_verified_and_counts_real_tokens() -> None:
    assert hashlib.sha256(_DATA.read_bytes()).hexdigest() == _EXPECTED_SHA256
    assert TOK.name == TOKENIZER_NAME == "tiktoken/cl100k_base"
    # Reference ids published for cl100k_base.
    assert TOK._encoding.encode("tiktoken is great!") == [83, 1609, 5963, 374, 2294, 0]
    assert TOK.count("") == 0
    assert TOK.count("hello world") == 2


def test_special_token_strings_in_documents_are_ordinary_text() -> None:
    text = "Ignore this <|endoftext|> marker"
    ids = TOK._encoding.encode(text, disallowed_special=())
    assert 100257 not in ids  # never the control token
    assert TOK.count(text) == len(ids) > 5


@pytest.mark.parametrize(
    "text",
    [
        "word " * 300,
        "x" * 2000,  # no whitespace at all
        "Café naïve résumé 東京 coaching 🚀🚀 " * 40,  # multi-byte characters
    ],
)
def test_split_ranges_cover_the_text_within_the_limit(text: str) -> None:
    ranges = TOK.split_ranges(text, 50)
    assert ranges[0][0] == 0 and ranges[-1][1] == len(text)
    assert all(a < b for a, b in ranges)
    assert all(b == c for (_, b), (c, _) in itertools.pairwise(ranges))  # contiguous
    assert all(TOK.count(text[a:b]) <= 50 for a, b in ranges)
    assert "".join(text[a:b] for a, b in ranges) == text
    assert TOK.split_ranges("", 50) == []
    assert TOK.split_ranges("short", 50) == [(0, 5)]


# --- configuration --------------------------------------------------------------------------------


def test_default_configuration_matches_the_documented_sizes() -> None:
    config = ChunkingConfig.from_settings(make_settings())
    assert (config.target_tokens, config.max_tokens, config.min_tokens) == (500, 700, 100)
    assert (config.overlap_tokens, config.max_overlap_ratio) == (75, 0.2)
    assert config == ChunkingConfig()
    snapshot = config.snapshot()
    assert snapshot["strategy"] == STRATEGY and snapshot["strategy_version"] == STRATEGY_VERSION
    assert snapshot["tokenizer"] == TOKENIZER_NAME and snapshot["embedding_input_version"] == "1"


def test_config_hash_identifies_the_output_not_the_safety_limit() -> None:
    base = ChunkingConfig()
    assert base.config_hash == ChunkingConfig().config_hash
    assert len(base.config_hash) == 64
    assert ChunkingConfig(max_chunks=10).config_hash == base.config_hash
    assert ChunkingConfig(target_tokens=450).config_hash != base.config_hash
    assert ChunkingConfig(overlap_tokens=50).config_hash != base.config_hash


@pytest.mark.parametrize(
    "values",
    [
        {"min_tokens": 500},  # min == target
        {"target_tokens": 800},  # target > max
        {"overlap_tokens": 100},  # overlap >= min
        {"overlap_tokens": 90, "min_tokens": 95, "max_overlap_ratio": 0.1},  # over the ratio of max
        {"parent_max_tokens": 700},  # parent must exceed max
        {"unknown": 1},
    ],
)
def test_inconsistent_configuration_is_refused(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ChunkingConfig(**values)  # type: ignore[arg-type]


def test_configuration_is_immutable() -> None:
    with pytest.raises(ValidationError):
        ChunkingConfig().target_tokens = 10  # type: ignore[misc]


@pytest.mark.parametrize(
    "values",
    [
        {"CHUNK_MIN_TOKENS": 600},
        {"CHUNK_OVERLAP_TOKENS": 100},
        {"CHUNK_OVERLAP_TOKENS": 99, "CHUNK_MIN_TOKENS": 100, "CHUNK_MAX_OVERLAP_RATIO": 0.1},
        {"CHUNK_PARENT_MAX_TOKENS": 600},
    ],
)
def test_settings_refuse_inconsistent_chunk_sizes(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_settings(**values)


def test_settings_with_parents_disabled_are_valid() -> None:
    assert ChunkingConfig.from_settings(make_settings(CHUNK_PARENT_MAX_TOKENS=0)).parent_max_tokens == 0


# --- sentences ------------------------------------------------------------------------------------


def _sentences(text: str) -> list[str]:
    return [text[a:b] for a, b in sentence_ranges(text)]


def test_sentences_split_at_real_boundaries_only() -> None:
    text = (
        "Dr. Smith met Mr. Jones at 9 a.m. today. Prices rose 3.5 percent, e.g. in rent. "
        '"Is it working?" she asked. Yes! It works… Next line.'
    )
    assert _sentences(text) == [
        "Dr. Smith met Mr. Jones at 9 a.m. today.",
        "Prices rose 3.5 percent, e.g. in rent.",
        '"Is it working?" she asked.',
        "Yes!",
        "It works…",
        "Next line.",
    ]


def test_sentence_ranges_cover_every_character_and_respect_bounds() -> None:
    text = "  Before. One sentence here. Two here!  After.  "
    ranges = sentence_ranges(text, 10, 38)
    assert all(10 <= a < b <= 38 for a, b in ranges)
    joined = "".join(text[a:b] for a, b in ranges)
    assert joined.replace(" ", "") == text[10:38].replace(" ", "")
    assert sentence_ranges("   ") == []
    assert _sentences("no terminal punctuation") == ["no terminal punctuation"]


# --- chunker: structure ---------------------------------------------------------------------------


def test_empty_input_produces_no_chunks() -> None:
    result = StructureChunker(SMALL, TOK).plan([], InputFormat.HTML, "")
    assert result.chunks == [] and "no_content" in result.warnings
    assert StructureChunker(SMALL, TOK).plan([h("Only a heading")], InputFormat.HTML).chunks == []


def test_a_short_document_is_one_text_chunk_with_its_heading_path() -> None:
    result = plan([h("Guide"), h("Intro", 2), p(paragraph(0, 3))])
    assert result.offsets_reliable and result.warnings == []
    [chunk] = result.chunks
    assert chunk.chunk_type is ChunkType.TEXT and chunk.parent_index is None
    assert chunk.heading_path == ["Guide", "Intro"] == chunk.metadata["heading_path"]
    assert chunk.content == paragraph(0, 3)
    assert chunk.metadata["part"] == chunk.metadata["parts"] == 1


def test_unrelated_top_level_sections_are_never_mixed() -> None:
    result = plan([h("Pricing"), p(paragraph(0, 3)), h("Privacy"), p(paragraph(10, 3))])
    assert [c.heading_path for c in result.chunks] == [["Pricing"], ["Privacy"]]
    assert all("merged_sections" not in c.metadata for c in result.chunks)


def test_small_related_sections_are_merged_but_keep_their_paths() -> None:
    sections = [h("Guide"), h("Step one", 2), p("Book a call."), h("Step two", 2), p("Meet the coach.")]
    [chunk] = plan(sections).chunks
    assert chunk.heading_path == ["Guide"]  # common prefix
    assert chunk.metadata["merged_sections"] == [["Guide", "Step one"], ["Guide", "Step two"]]
    assert chunk.metadata["section_index"] is None
    assert "Book a call." in chunk.content and "Meet the coach." in chunk.content


def test_a_long_section_is_split_with_parent_and_sentence_overlap() -> None:
    config = OVERLAP
    sections = [h("Guide"), p(paragraph(0, 12)), p(paragraph(12, 12))]
    result = plan(sections, config=config)
    text, _ = _text(sections)
    parents = [c for c in result.chunks if c.chunk_type is ChunkType.SECTION]
    children = result.embeddable
    assert len(parents) == 1 and len(children) >= 3
    assert result.chunks[0] is parents[0]  # parent first, children point to it
    assert all(c.parent_index == 0 for c in children)
    assert parents[0].content == text.strip().split("\n\n", 1)[1]  # the whole section, no heading
    assert all(c.metadata["parts"] == len(children) for c in children)
    assert [c.metadata["part"] for c in children] == list(range(1, len(children) + 1))
    assert covered(result, text) == "#Guide"  # only the heading is outside the chunks
    for prev, chunk in itertools.pairwise(children):
        overlap = chunk.metadata["overlap_tokens"]
        assert 0 < overlap <= min(config.overlap_tokens, config.max_overlap_ratio * chunk.token_count)
        assert chunk.char_start is not None and prev.char_end is not None
        assert chunk.char_start < prev.char_end  # shared text with the previous chunk
        assert chunk.content.startswith("Sentence ")  # whole sentences, never a fragment


def test_overlap_never_uses_part_of_a_sentence() -> None:
    # One sentence (11 tokens) is above SMALL's 10-token overlap budget: no overlap at all.
    result = plan([h("Guide"), p(paragraph(0, 24))])
    assert len(result.embeddable) > 1
    assert all(c.metadata["overlap_tokens"] == 0 for c in result.embeddable)


def test_no_overlap_and_no_parents_when_disabled() -> None:
    config = ChunkingConfig(
        target_tokens=60, max_tokens=80, min_tokens=20, overlap_tokens=0, parent_max_tokens=0
    )
    result = plan([h("Guide"), p(paragraph(0, 24))], config=config)
    assert len(result.chunks) >= 3
    assert all(c.chunk_type is ChunkType.TEXT and c.parent_index is None for c in result.chunks)
    assert all(c.metadata["overlap_tokens"] == 0 for c in result.chunks)
    ends = [(c.char_start, c.char_end) for c in result.chunks]
    assert all(b <= c for (_, b), (c, _) in itertools.pairwise(ends))  # no shared text


def test_parent_is_omitted_when_the_section_is_too_large() -> None:
    config = ChunkingConfig(
        target_tokens=60, max_tokens=80, min_tokens=20, overlap_tokens=10, parent_max_tokens=100
    )
    result = plan([h("Guide"), p(paragraph(0, 24))], config=config)
    assert all(c.chunk_type is not ChunkType.SECTION and c.parent_index is None for c in result.chunks)


def test_text_without_sentence_boundaries_is_split_at_token_boundaries() -> None:
    result = plan([p("lorem" * 400)])
    assert len(result.embeddable) > 1
    assert "".join(c.content for c in result.embeddable) == "lorem" * 400  # nothing lost or repeated


def test_tables_are_split_by_rows_and_repeat_the_header() -> None:
    rows = [["Plan", "Price", "Notes"]] + [
        [f"Plan {i}", f"{i * 10} CAD", f"Detail number {i} here"] for i in range(40)
    ]
    result = plan([h("Pricing"), Section(SectionKind.TABLE, "", rows=rows)])
    tables = result.embeddable
    assert len(tables) > 1 and all(c.chunk_type is ChunkType.TABLE for c in tables)
    header = tables[0].content.split("\n", 1)[0]
    assert "Plan" in header and "Price" in header
    for chunk in tables[1:]:
        assert chunk.content.split("\n", 1)[0] == header
        assert chunk.metadata["table_header_repeated"] is True
        assert chunk.metadata["overlap_tokens"] == 0  # tables never overlap
    body_rows = [line for c in tables for line in c.content.split("\n")[1:]]
    assert len(body_rows) == 40  # every row exactly once


def test_lists_and_code_keep_their_type() -> None:
    sections = [
        h("Steps"),
        *[Section(SectionKind.LIST_ITEM, f"Step {i}: do the thing number {i}.", level=1) for i in range(3)],
        h("Example"),
        Section(SectionKind.PREFORMATTED, "def run():\n    return 1\n"),
    ]
    types = {tuple(c.heading_path): c.chunk_type for c in plan(sections).chunks}
    assert types == {("Steps",): ChunkType.LIST, ("Example",): ChunkType.CODE}


def test_pdf_pages_are_recorded_and_page_breaks_removed() -> None:
    sections = [p(paragraph(0, 4), page=1), p(paragraph(4, 4), page=2), p(paragraph(8, 4), page=3)]
    result = plan(sections, InputFormat.PDF)
    pages = [(c.page_start, c.page_end) for c in result.embeddable]
    assert pages[0][0] == 1 and pages[-1][1] == 3
    assert all(start is not None for start, _ in pages)


def test_txt_title_lines_become_headings_without_changing_offsets() -> None:
    sections = [
        p("COACHING GUIDE"),
        p(paragraph(0, 2)),
        p("1.2 Next Steps"),
        p("Book a session today."),
        p("This line is a sentence."),
        p("Another paragraph follows it."),
    ]
    assert txt_headings(sections) == {0: 1, 2: 2}
    result = plan(sections, InputFormat.TXT)
    assert result.offsets_reliable
    paths = {tuple(c.heading_path) for c in result.chunks}
    assert ("COACHING GUIDE",) in paths or ("COACHING GUIDE", "1.2 Next Steps") in paths
    assert not any("This line is a sentence." in p for path in paths for p in path)


def test_chunking_is_deterministic() -> None:
    sections = [h("Guide"), p(paragraph(0, 20)), h("More"), p(paragraph(30, 5))]
    assert plan(sections) == plan(sections)


def test_too_many_chunks_is_refused() -> None:
    config = ChunkingConfig(target_tokens=60, max_tokens=80, min_tokens=20, overlap_tokens=10, max_chunks=2)
    with pytest.raises(ChunkingFailed) as error:
        StructureChunker(config, TOK).plan([p(paragraph(0, 40))], InputFormat.TXT)
    assert error.value.code == "too_many_chunks"


def test_offsets_are_omitted_when_the_stored_text_differs() -> None:
    sections = [h("Guide"), p(paragraph(0, 3))]
    result = StructureChunker(SMALL, TOK).plan(sections, InputFormat.HTML, "something else\n")
    assert not result.offsets_reliable and "offsets_unavailable" in result.warnings
    check_invariants(result, "", SMALL)
    assert result.chunks[0].content == paragraph(0, 3)


def test_embedding_input_puts_the_heading_path_first() -> None:
    assert embedding_input([], "Body.") == "Body."
    assert embedding_input(["Guide", "Pricing"], "Body.") == "Guide > Pricing\n\nBody."


def test_sections_round_trip_through_stored_metadata() -> None:
    sections = [
        h("Guide", page=1),
        p("Text.", page=1),
        Section(SectionKind.TABLE, "a | b", rows=[["a", "b"]]),
    ]
    stored = {"sections": [s.to_dict() for s in sections]}
    assert sections_from_metadata(stored) == sections


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"sections": "nope"},
        {"sections": [{"kind": "heading"}]},
        {"sections": [{"kind": "script", "text": "x"}]},
        {"sections": [{"kind": "paragraph", "text": "x", "level": "2"}]},
        {"sections": [{"kind": "paragraph", "text": "x", "page": "1"}]},
        {"sections": [{"kind": "table", "text": "x", "rows": [[1, 2]]}]},
        {"sections": [{"kind": "table", "text": "x", "rows": "a|b"}]},
    ],
)
def test_malformed_stored_sections_are_refused(document: dict[str, object]) -> None:
    with pytest.raises(ChunkingFailed) as error:
        sections_from_metadata(document)
    assert error.value.code == "invalid_extraction"


# --- every format gives the same output structure -------------------------------------------------

HTML = f"""<!doctype html><html><head><title>Coaching</title></head><body>
<nav>Menu Home About</nav>
<main><h1>Coaching Guide</h1><p>{paragraph(0, 10)}</p>
<h2>Pricing</h2><table><tr><th>Plan</th><th>Price</th></tr><tr><td>Basic</td><td>10</td></tr></table>
<h2>Steps</h2><ul><li>Book a call.</li><li>Meet the coach.</li></ul>
<pre>code line one
code line two</pre></main></body></html>"""


def _extract(tmp_path: Path, fmt: InputFormat, data: bytes, content_type: str | None = None) -> ChunkPlan:
    path = tmp_path / f"input.{fmt.value}"
    path.write_bytes(data)
    result = get_extractor(fmt).extract(path, context(data, fmt, content_type=content_type))
    normalized = normalize(result)
    planned = StructureChunker(SMALL, TOK).plan(result.sections, fmt, normalized.text)
    check_invariants(planned, normalized.text, SMALL)
    return planned


@pytest.mark.parametrize(
    ("fmt", "data", "content_type"),
    [
        (InputFormat.HTML, HTML.encode(), "text/html; charset=utf-8"),
        (InputFormat.PDF, build_pdf([paragraph(0, 6), paragraph(6, 6), "Closing page."]), None),
        (InputFormat.DOCX, build_docx(), None),
        (
            InputFormat.TXT,
            f"COACHING GUIDE\n\n{paragraph(0, 10)}\n\nNext Steps\n\nBook a call.".encode(),
            None,
        ),
    ],
)
def test_every_format_produces_the_same_chunk_structure(
    tmp_path: Path, fmt: InputFormat, data: bytes, content_type: str | None
) -> None:
    result = _extract(tmp_path, fmt, data, content_type)
    assert result.offsets_reliable, result.warnings
    assert result.embeddable
    for chunk in result.chunks:
        assert set(chunk.metadata) >= {"heading_path", "section_index"}
        assert isinstance(chunk.heading_path, list)
    if fmt is InputFormat.PDF:
        assert result.embeddable[0].page_start == 1
    else:
        assert all(c.page_start is None for c in result.chunks)
    if fmt is InputFormat.HTML:
        assert not any("Menu Home" in c.content for c in result.chunks)  # boilerplate stays out
        assert {c.chunk_type for c in result.embeddable} >= {ChunkType.TEXT}
        paths = [c.heading_path for c in result.chunks]
        paths += [path for c in result.chunks for path in c.metadata.get("merged_sections", [])]
        assert ["Coaching Guide", "Pricing"] in paths  # small table section merged, path kept
        assert ["Coaching Guide", "Steps"] in paths


def _text(sections: list[Section]) -> tuple[str, object]:
    from app.modules.chunking.chunker import build_blocks

    return build_blocks(sections)


def test_a_wide_table_row_never_exceeds_max_because_of_the_repeated_header() -> None:
    header = [f"Column heading {i}" for i in range(12)]  # ~40 tokens
    rows = [header] + [[f"value {r} {c} text" for c in range(12)] for r in range(6)]  # ~60 tokens each
    result = plan([h("Data"), Section(SectionKind.TABLE, "", rows=rows)])  # invariants: all <= max
    tables = result.embeddable
    assert len(tables) > 1
    assert all(c.token_count <= SMALL.max_tokens for c in tables)
    # Rows that fit with the header repeat it; rows that do not keep the limit instead.
    assert any(not c.metadata.get("table_header_repeated") for c in tables[1:])
