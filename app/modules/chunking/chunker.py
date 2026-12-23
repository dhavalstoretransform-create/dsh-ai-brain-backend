"""Structure-aware recursive chunking (strategy ``structure_recursive``).

Input: the structured sections of a successful extraction (headings with levels, paragraphs,
list items, tables with rows, quotes, preformatted text; PDF page numbers) and its normalised
text. Every format (HTML, PDF, DOCX, TXT) arrives in this one shape, so one algorithm serves
all of them and produces one output structure.

1. **Blocks.** The normalised text is rebuilt from the sections with the Stage 3.5 normaliser's
   own rendering, recording each block's character range and its heading path (the stack of
   enclosing headings). When the rebuilt text equals the stored normalised text, chunk
   offsets are exact positions in that text; otherwise offsets are omitted (never guessed).
   TXT has no markup, so short title-like lines are promoted to headings conservatively.
2. **Sections.** Consecutive blocks under the same heading path form a section. Chunks never
   span two sections, so unrelated parts of a page or document are not mixed.
3. **Recursive splitting.** A block that does not fit ``max_tokens`` is split at the most
   meaningful boundary available: table rows (header row repeated), list and code lines,
   then sentences, and only as a last resort at token boundaries.
4. **Packing.** Pieces are packed in order up to ``target_tokens`` (never above
   ``max_tokens``); a chunk still below ``min_tokens`` takes the next piece when it fits, and
   a PDF page change closes a chunk that already reached ``min_tokens``.
5. **Merging.** A chunk below ``min_tokens`` is merged with an adjacent chunk of a related
   section (same top-level heading) when the result fits ``max_tokens``.
6. **Overlap.** Consecutive chunks of one section share up to ``overlap_tokens`` of whole
   sentences (at most ``max_overlap_ratio`` of the chunk), never across sections.
7. **Parents.** A section split into several chunks gets one parent chunk (type ``section``)
   with the whole section, when it fits ``parent_max_tokens``. Parents give retrieval more
   context; they are not embedded.

Token counts are exact (tiktoken) and every chunk is re-counted after assembly; content is the
text itself, never instructions. The algorithm is deterministic: the same input and
configuration always give the same chunks.
"""

import hashlib
import itertools
import re
from dataclasses import dataclass, field
from typing import Any

from app.modules.chunking.config import ChunkingConfig
from app.modules.chunking.sentences import sentence_ranges
from app.modules.chunking.tokenizer import Tokenizer
from app.modules.extraction.normalize import _heading_levels, _render, clean_text
from app.modules.extraction.types import InputFormat, Section, SectionKind
from app.modules.knowledge.constants import ChunkType

PAGE_BREAK = "\f\n"


class ChunkingFailed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(code)
        self.code = code
        self.message = message


EMBEDDABLE_TYPES = frozenset({ChunkType.TEXT, ChunkType.LIST, ChunkType.TABLE, ChunkType.CODE})


@dataclass(slots=True)
class Block:
    kind: SectionKind
    start: int
    end: int
    path: tuple[str, ...]
    page: int | None
    section: int  # index of the section (heading path run) this block belongs to
    lines: list[tuple[int, int]] = field(default_factory=list)  # tables / code / lists


@dataclass(slots=True)
class Piece:
    start: int
    end: int
    tokens: int
    block: int  # index into the blocks list


@dataclass(slots=True)
class Draft:
    section: int
    path: tuple[str, ...]
    pieces: list[Piece]
    tokens: int = 0
    header: tuple[int, int] | None = None  # repeated table header row prepended to the content
    overlap_start: int | None = None
    overlap_tokens: int = 0
    merged_paths: list[tuple[str, ...]] = field(default_factory=list)

    @property
    def start(self) -> int:
        return self.pieces[0].start

    @property
    def end(self) -> int:
        return self.pieces[-1].end


@dataclass(slots=True)
class PlannedChunk:
    index: int
    chunk_type: ChunkType
    content: str
    content_hash: str
    token_count: int
    char_start: int | None
    char_end: int | None
    heading_path: list[str]
    page_start: int | None
    page_end: int | None
    parent_index: int | None
    metadata: dict[str, Any]


@dataclass(slots=True)
class ChunkPlan:
    chunks: list[PlannedChunk]
    offsets_reliable: bool
    warnings: list[str]

    @property
    def embeddable(self) -> list[PlannedChunk]:
        return [c for c in self.chunks if c.chunk_type in EMBEDDABLE_TYPES]


def embedding_input(heading_path: list[str], content: str) -> str:
    """The exact text sent to an embedding model for one chunk (``EMBEDDING_INPUT_VERSION`` 1):
    the heading path as context, then the chunk. Kept here so its checksum is reproducible."""
    if not heading_path:
        return content
    return " > ".join(heading_path) + "\n\n" + content


def sections_from_metadata(document: dict[str, Any]) -> list[Section]:
    """Rebuild typed sections from a stored extraction metadata document (validated shape)."""
    raw = document.get("sections")
    if not isinstance(raw, list):
        raise ChunkingFailed("invalid_extraction", "The extraction has no section list.")
    sections: list[Section] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            raise ChunkingFailed("invalid_extraction", "The extraction section list is malformed.")
        try:
            kind = SectionKind(item.get("kind"))
        except ValueError:
            raise ChunkingFailed("invalid_extraction", "Unknown section kind in the extraction.") from None
        level, page, rows = item.get("level", 0), item.get("page"), item.get("rows")
        if not isinstance(level, int) or (page is not None and not isinstance(page, int)):
            raise ChunkingFailed("invalid_extraction", "The extraction section list is malformed.")
        if rows is not None and not (
            isinstance(rows, list)
            and all(isinstance(r, list) and all(isinstance(c, str) for c in r) for r in rows)
        ):
            raise ChunkingFailed("invalid_extraction", "The extraction table rows are malformed.")
        sections.append(Section(kind=kind, text=item["text"], level=level, page=page, rows=rows))
    return sections


# --- TXT heading detection ----------------------------------------------------------------------

_NUMBERED = re.compile(r"^(\d+(?:\.\d+){0,5})\.?\s+\S")
_MARKDOWN = re.compile(r"^(#{1,6})\s+\S")


def _txt_heading_level(text: str, next_is_paragraph: bool) -> int | None:
    """Conservative: a single short line without sentence punctuation, followed by a paragraph,
    that looks like a title (Markdown ``#``, numbered, ALL CAPS or Title Case)."""
    line = text.strip()
    if not next_is_paragraph or "\n" in line or not 2 <= len(line) <= 80 or len(line.split()) > 12:
        return None
    if markdown := _MARKDOWN.match(line):
        return len(markdown.group(1))
    if line[-1] in ".,;!?" or not any(ch.isalpha() for ch in line):
        return None
    if numbered := _NUMBERED.match(line):
        return min(numbered.group(1).count(".") + 1, 6)
    words = [w for w in re.findall(r"[^\W\d_]+", line) if len(w) > 3]
    if line.isupper() and len(line) >= 4:
        return 1
    if words and all(w[0].isupper() for w in words) and line[0].isupper():
        return 1
    return None


def txt_headings(sections: list[Section]) -> dict[int, int]:
    """Section index -> heading level for TXT paragraphs that look like headings. They keep
    their plain rendering (so offsets still match the stored text) and only shape the path."""
    found: dict[int, int] = {}
    for i, section in enumerate(sections):
        nxt = sections[i + 1] if i + 1 < len(sections) else None
        if section.kind is SectionKind.PARAGRAPH:
            level = _txt_heading_level(section.text, nxt is not None and nxt.kind is SectionKind.PARAGRAPH)
            if level is not None:
                found[i] = level
    return found


# --- Blocks -------------------------------------------------------------------------------------


def build_blocks(sections: list[Section], promoted: dict[int, int] | None = None) -> tuple[str, list[Block]]:
    """Replay the normaliser: the rebuilt text and every non-heading block's range and path.
    ``promoted``: paragraphs treated as headings (TXT) without changing their rendering."""
    promoted = promoted or {}
    levels = _heading_levels(sections)
    parts: list[str] = []
    length = 0
    blocks: list[Block] = []
    stack: list[str] = []
    section_index = -1
    last_path: tuple[str, ...] | None = None
    current_page: int | None = None
    for index, section in enumerate(sections):
        level = levels.get(index, section.level)
        rendered = _render(section, level)
        if not rendered:
            continue
        if section.page is not None and section.page != current_page:
            if current_page is not None:
                parts.append(PAGE_BREAK)
                length += len(PAGE_BREAK)
            current_page = section.page
        start = length
        parts.append(rendered + "\n\n")
        length += len(rendered) + 2
        if section.kind is SectionKind.HEADING or index in promoted:
            level = promoted.get(index, level)
            title = clean_text(section.text).replace("\n", " ")[:300]
            del stack[level - 1 :]
            stack.extend([""] * (level - 1 - len(stack)))
            stack.append(title)
            continue
        path = tuple(p for p in stack if p)
        if path != last_path:
            section_index += 1
            last_path = path
        block = Block(section.kind, start, start + len(rendered), path, section.page, section_index)
        if section.kind in (
            SectionKind.TABLE,
            SectionKind.PREFORMATTED,
            SectionKind.LIST_ITEM,
            SectionKind.QUOTE,
        ):
            cursor = start
            for line in rendered.split("\n"):
                if line.strip():
                    block.lines.append((cursor, cursor + len(line)))
                cursor += len(line) + 1
        blocks.append(block)
    text = "".join(parts).rstrip("\n")
    return (text + "\n" if text else ""), blocks


# --- Chunker ------------------------------------------------------------------------------------


class StructureChunker:
    def __init__(self, config: ChunkingConfig, tokenizer: Tokenizer):
        self.config = config
        self.tokenizer = tokenizer

    def plan(
        self, sections: list[Section], input_format: InputFormat, normalized_text: str | None = None
    ) -> ChunkPlan:
        warnings: list[str] = []
        promoted = txt_headings(sections) if input_format is InputFormat.TXT else {}
        text, blocks = build_blocks(sections, promoted)
        reliable = normalized_text is not None and text == normalized_text
        if not reliable:
            warnings.append("offsets_unavailable")
        if not blocks:
            return ChunkPlan([], reliable, [*warnings, "no_content"])
        self._text = text
        self._blocks = blocks
        drafts: list[Draft] = []
        for section in self._sections(blocks):
            drafts.extend(self._pack(section))
        drafts = self._merge_small(drafts)
        self._add_overlap(drafts)
        drafts = self._enforce_max(drafts)
        chunks = self._finalise(drafts, reliable)
        if len(chunks) > self.config.max_chunks:
            raise ChunkingFailed(
                "too_many_chunks", f"The document would produce more than {self.config.max_chunks} chunks."
            )
        return ChunkPlan(chunks, reliable, warnings)

    # -- helpers ---------------------------------------------------------------------------------

    def _count(self, start: int, end: int) -> int:
        return self.tokenizer.count(self._text[start:end])

    @staticmethod
    def _sections(blocks: list[Block]) -> list[list[int]]:
        groups: list[list[int]] = []
        for i, block in enumerate(blocks):
            if groups and blocks[groups[-1][-1]].section == block.section:
                groups[-1].append(i)
            else:
                groups.append([i])
        return groups

    def _pieces(self, index: int) -> list[Piece]:
        """Split one block into pieces that each fit ``max_tokens`` (recursive descent)."""
        block = self._blocks[index]
        limit = self.config.max_tokens
        tokens = self._count(block.start, block.end)
        if tokens <= limit and block.kind is not SectionKind.TABLE:
            return [Piece(block.start, block.end, tokens, index)]
        if block.lines and len(block.lines) > 1:
            ranges = block.lines
        else:
            ranges = sentence_ranges(self._text, block.start, block.end)
        pieces: list[Piece] = []
        for start, end in ranges:
            count = self._count(start, end)
            if count <= limit:
                pieces.append(Piece(start, end, count, index))
                continue
            sub = sentence_ranges(self._text, start, end) if block.lines else [(start, end)]
            for s, e in sub:
                n = self._count(s, e)
                if n <= limit:
                    pieces.append(Piece(s, e, n, index))
                    continue
                for a, b in self.tokenizer.split_ranges(self._text[s:e], limit):
                    pieces.append(Piece(s + a, s + b, self._count(s + a, s + b), index))
        return pieces

    def _pack(self, group: list[int]) -> list[Draft]:
        cfg = self.config
        blocks = self._blocks
        path = blocks[group[0]].path
        section = blocks[group[0]].section
        drafts: list[Draft] = []
        current: list[Piece] = []
        total = 0
        for index in group:
            block = blocks[index]
            for piece in self._pieces(index):
                page_changed = bool(current) and blocks[current[-1].block].page != block.page
                fits_target = total + piece.tokens <= cfg.target_tokens
                fits_max = total + piece.tokens <= cfg.max_tokens
                if current and (
                    (page_changed and total >= cfg.min_tokens)
                    or not (fits_target or (total < cfg.min_tokens and fits_max))
                ):
                    drafts.append(Draft(section, path, current, total))
                    current, total = [], 0
                current.append(piece)
                total += piece.tokens + (1 if len(current) > 1 else 0)
        if current:
            drafts.append(Draft(section, path, current, total))
        for draft in drafts:
            self._table_header(draft)
            draft.tokens = self._draft_tokens(draft)
        return drafts

    def _table_header(self, draft: Draft) -> None:
        """A chunk that starts inside a table (not at its first row) repeats the header row."""
        first = draft.pieces[0]
        block = self._blocks[first.block]
        if block.kind is SectionKind.TABLE and block.lines and first.start > block.lines[0][0]:
            draft.header = block.lines[0]

    def _content(self, draft: Draft) -> str:
        start = draft.overlap_start if draft.overlap_start is not None else draft.start
        body = self._text[start : draft.end].replace(PAGE_BREAK, "")
        if draft.header is not None:
            return self._text[draft.header[0] : draft.header[1]] + "\n" + body
        return body

    def _draft_tokens(self, draft: Draft) -> int:
        return self.tokenizer.count(self._content(draft))

    @staticmethod
    def _related(a: Draft, b: Draft) -> bool:
        if a.header is not None or b.header is not None:
            return False
        if a.section == b.section:
            return True
        return (a.path[:1] == b.path[:1]) and bool(a.path or b.path) and bool(a.path[:1])

    def _merge_small(self, drafts: list[Draft]) -> list[Draft]:
        cfg = self.config
        merged: list[Draft] = []
        for draft in drafts:
            if merged:
                prev = merged[-1]
                small = prev.tokens < cfg.min_tokens or draft.tokens < cfg.min_tokens
                if small and self._related(prev, draft):
                    candidate = Draft(
                        prev.section if prev.section == draft.section else -1,
                        _common_prefix(prev.path, draft.path),
                        prev.pieces + draft.pieces,
                        merged_paths=[*(prev.merged_paths or [prev.path]), draft.path],
                    )
                    candidate.tokens = self._draft_tokens(candidate)
                    if candidate.tokens <= cfg.max_tokens:
                        if prev.section == draft.section:
                            candidate.section = prev.section
                            candidate.merged_paths = prev.merged_paths
                        merged[-1] = candidate
                        continue
            merged.append(draft)
        return merged

    def _add_overlap(self, drafts: list[Draft]) -> None:
        cfg = self.config
        if not cfg.overlap_tokens:
            return
        for prev, draft in itertools.pairwise(drafts):
            if draft.section < 0 or prev.section != draft.section or draft.header is not None:
                continue
            limit = min(cfg.overlap_tokens, int(draft.tokens * cfg.max_overlap_ratio))
            if limit <= 0:
                continue
            last = prev.pieces[-1]
            candidates = sentence_ranges(self._text, prev.start, last.end)
            best: int | None = None
            used = 0
            for start, _ in reversed(candidates):
                if start < prev.start:
                    break
                n = self._count(start, last.end)
                if n > limit:
                    break
                best, used = start, n
            if best is None:
                continue
            draft.overlap_start = best
            tokens = self._draft_tokens(draft)
            if tokens > cfg.max_tokens:
                draft.overlap_start = None
                continue
            draft.overlap_tokens, draft.tokens = used, tokens

    def _enforce_max(self, drafts: list[Draft]) -> list[Draft]:
        """Exact re-count; a chunk over ``max_tokens`` (joins can add tokens) is halved."""
        out: list[Draft] = []
        for draft in drafts:
            if draft.tokens > self.config.max_tokens and len(draft.pieces) == 1 and draft.header:
                # One row that only fits without the repeated header: keep the limit, drop the header.
                draft.header = None
                draft.tokens = self._draft_tokens(draft)
            if draft.tokens <= self.config.max_tokens or len(draft.pieces) == 1:
                out.append(draft)
                continue
            draft.overlap_start, draft.overlap_tokens = None, 0
            mid = len(draft.pieces) // 2
            halves = [
                Draft(draft.section, draft.path, draft.pieces[:mid], merged_paths=draft.merged_paths),
                Draft(draft.section, draft.path, draft.pieces[mid:], merged_paths=draft.merged_paths),
            ]
            for half in halves:
                self._table_header(half)
                half.tokens = self._draft_tokens(half)
            out.extend(self._enforce_max(halves))
        return out

    def _finalise(self, drafts: list[Draft], reliable: bool) -> list[PlannedChunk]:
        cfg = self.config
        chunks: list[PlannedChunk] = []
        counts: dict[int, int] = {}
        for draft in drafts:
            if draft.section >= 0:
                counts[draft.section] = counts.get(draft.section, 0) + 1
        parents: dict[int, int] = {}
        part: dict[int, int] = {}
        for draft in drafts:
            section = draft.section
            if (
                cfg.parent_max_tokens
                and section >= 0
                and counts.get(section, 0) > 1
                and section not in parents
                and section not in part
            ):
                parent = self._parent(section, len(chunks), reliable)
                if parent is not None:
                    parents[section] = parent.index
                    chunks.append(parent)
            part[section] = part.get(section, 0) + 1
            content = self._content(draft)
            if not content.strip():
                continue
            kinds = {self._blocks[p.block].kind for p in draft.pieces}
            pages = [
                self._blocks[p.block].page for p in draft.pieces if self._blocks[p.block].page is not None
            ]
            start = draft.overlap_start if draft.overlap_start is not None else draft.start
            metadata: dict[str, Any] = {
                "heading_path": list(draft.path),
                "section_index": section,
                "part": part[section],
                "parts": counts.get(section, 1),
                "overlap_tokens": draft.overlap_tokens,
            }
            if draft.header is not None:
                metadata["table_header_repeated"] = True
            if len(draft.merged_paths) > 1:
                metadata["merged_sections"] = [list(p) for p in draft.merged_paths]
                metadata["section_index"] = None
            chunks.append(
                PlannedChunk(
                    index=len(chunks),
                    chunk_type=_chunk_type(kinds),
                    content=content,
                    content_hash=hashlib.sha256(content.encode()).hexdigest(),
                    token_count=self.tokenizer.count(content),
                    char_start=start if reliable else None,
                    char_end=draft.end if reliable else None,
                    heading_path=list(draft.path),
                    page_start=min(pages) if pages else None,
                    page_end=max(pages) if pages else None,
                    parent_index=parents.get(section),
                    metadata=metadata,
                )
            )
        return chunks

    def _parent(self, section: int, index: int, reliable: bool) -> PlannedChunk | None:
        members = [b for b in self._blocks if b.section == section]
        start, end = members[0].start, members[-1].end
        content = self._text[start:end].replace(PAGE_BREAK, "")
        tokens = self.tokenizer.count(content)
        if tokens > self.config.parent_max_tokens:
            return None
        pages = [b.page for b in members if b.page is not None]
        return PlannedChunk(
            index=index,
            chunk_type=ChunkType.SECTION,
            content=content,
            content_hash=hashlib.sha256(content.encode()).hexdigest(),
            token_count=tokens,
            char_start=start if reliable else None,
            char_end=end if reliable else None,
            heading_path=list(members[0].path),
            page_start=min(pages) if pages else None,
            page_end=max(pages) if pages else None,
            parent_index=None,
            metadata={"heading_path": list(members[0].path), "section_index": section, "embed": False},
        )


def _common_prefix(a: tuple[str, ...], b: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        out.append(x)
    return tuple(out)


def _chunk_type(kinds: set[SectionKind]) -> ChunkType:
    if kinds == {SectionKind.LIST_ITEM}:
        return ChunkType.LIST
    if kinds == {SectionKind.TABLE}:
        return ChunkType.TABLE
    if kinds == {SectionKind.PREFORMATTED}:
        return ChunkType.CODE
    return ChunkType.TEXT
