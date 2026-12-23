"""HTML text extraction with the standard library parser: no JavaScript, no browser, no network.

* The document is parsed into a small, bounded tree (node count and depth limits). Entities and
  character references are decoded by the parser; comments and processing instructions vanish.
* Never rendered: ``script``, ``style``, ``noscript``, ``template``, ``svg``, ``math``, embedded
  frames and objects, form controls, hidden elements (``hidden``, ``aria-hidden="true"``,
  inline ``display:none``).
* Removed as clear non-content: ``nav``, ``aside``, navigation/banner/contentinfo/complementary/
  search roles, and page-level ``header``/``footer`` (kept inside ``article``/``main``). The
  amount of text removed this way is reported (``discarded_chars``), never dropped silently.
* Main content: ``main`` / ``role=main``, else a single ``article``, else ``body`` (with the
  ``main_content_fallback`` warning). If the chosen element holds little of the page's text,
  the whole body is used instead (``main_content_too_small``).
* Structure kept: headings, paragraphs, (nested) lists, data tables as rows of cells,
  preformatted text, quotes. Layout tables are read as ordinary containers.
* Metadata: title, description, author, canonical URL, publication date (explicit meta tags
  only, ISO 8601), language (``<html lang>`` or ``Content-Language``), robots meta and the HTTP
  metadata the fetcher recorded.
"""

import codecs
import re
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from app.modules.extraction.extractors.base import Extractor, check_text_budget, heading, join_sections
from app.modules.extraction.types import (
    ExtractionContext,
    ExtractionFailed,
    ExtractionResult,
    ExtractionStatus,
    InputFormat,
    Section,
    SectionKind,
)

MAX_DEPTH = 256
MAIN_MIN_SHARE = 0.25  # main content must hold at least this share of the body's text …
MAIN_MIN_CHARS = 200  # … unless it already has this many characters
_HTML_TYPES = ("text/html",)
_SNIFF_BYTES = 4096

VOID = frozenset("area base br col embed hr img input keygen link meta param source track wbr".split())
NEVER_RENDER = frozenset(
    "script style noscript template svg math iframe frame frameset object embed applet canvas "
    "audio video picture map input select option optgroup button textarea datalist dialog head".split()
)
NON_CONTENT_TAGS = frozenset({"nav", "aside"})
PAGE_CHROME_TAGS = frozenset({"header", "footer"})
NON_CONTENT_ROLES = frozenset({"navigation", "banner", "contentinfo", "complementary", "search"})
HEADINGS = {f"h{n}": n for n in range(1, 7)}
BLOCK = frozenset(
    "address article aside blockquote details dialog dd div dl dt fieldset figcaption figure footer "
    "form h1 h2 h3 h4 h5 h6 header hgroup hr li main nav ol p pre section summary table ul caption "
    "body html center".split()
)
_CLOSES_P = BLOCK - {"li", "dd", "dt", "caption", "body", "html"}
_P_SCOPE = frozenset({"td", "th", "table", "li", "body", "html", "button", "blockquote"})
_LANG = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8}){0,4}$")
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-:.]{1,40})""", re.I)
_SPACE = re.compile(r"\s+")
_DATE_META = (
    "article:published_time",
    "datepublished",
    "date",
    "dc.date",
    "dc.date.issued",
    "dcterms.date",
    "dcterms.issued",
    "pubdate",
    "publish_date",
    "publication_date",
)


class Node:
    __slots__ = ("attrs", "children", "parent", "tag")

    def __init__(self, tag: str, attrs: dict[str, str], parent: "Node | None") -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[Node | str] = []
        self.parent = parent


class TreeBuilder(HTMLParser):
    """A forgiving, bounded HTML tree builder (enough structure for text extraction)."""

    def __init__(self, max_nodes: int) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", {}, None)
        self.stack: list[Node] = [self.root]
        self.nodes = 0
        self.max_nodes = max_nodes
        self.truncated_depth = False

    def _count(self) -> None:
        self.nodes += 1
        if self.nodes > self.max_nodes:
            raise ExtractionFailed("html_too_complex", "The page has too many elements.")

    def _close_to(self, tag: str, boundary: frozenset[str]) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            current = self.stack[index].tag
            if current == tag:
                del self.stack[index:]
                return
            if current in boundary:
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._count()
        if tag in _CLOSES_P:
            self._close_to("p", _P_SCOPE)
        if tag == "li":
            self._close_to("li", frozenset({"ul", "ol", "menu", "table"}))
        elif tag in ("dt", "dd"):
            self._close_to("dt", frozenset({"dl", "table"}))
            self._close_to("dd", frozenset({"dl", "table"}))
        elif tag == "tr":
            self._close_to("tr", frozenset({"table", "tbody", "thead", "tfoot"}))
        elif tag in ("td", "th"):
            self._close_to("td", frozenset({"tr", "table"}))
            self._close_to("th", frozenset({"tr", "table"}))
        elif tag in ("tbody", "thead", "tfoot"):
            for inner in ("tbody", "thead", "tfoot"):
                self._close_to(inner, frozenset({"table"}))
        parent = self.stack[-1]
        node = Node(tag, {k.lower(): (v or "") for k, v in attrs[:64]}, parent)
        parent.children.append(node)
        if tag in VOID:
            return
        if len(self.stack) >= MAX_DEPTH:
            # Too deep: keep the text (the node becomes a leaf, its content goes to the parent).
            self.truncated_depth = True
            return
        self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._count()
        parent = self.stack[-1]
        parent.children.append(Node(tag, {k.lower(): (v or "") for k, v in attrs[:64]}, parent))

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID:
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            children = self.stack[-1].children
            if children and isinstance(children[-1], str):
                children[-1] += data
            else:
                self._count()
                children.append(data)


# ---------------------------------------------------------------------------------------- helpers


def _iter(node: Node):  # type: ignore[no-untyped-def]
    """Depth-first, iterative (no recursion limit on deep trees)."""
    stack: list[Node] = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(child for child in reversed(current.children) if isinstance(child, Node))


def _text(node: Node | str, *, skip=None) -> str:  # type: ignore[no-untyped-def]
    if isinstance(node, str):
        return node
    parts: list[str] = []
    stack: list[Node | str] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            parts.append(current)
        elif current.tag in NEVER_RENDER and current is not node:
            continue
        elif skip is not None and current is not node and skip(current):
            continue
        else:
            stack.extend(reversed(current.children))
    return "".join(parts)


def _collapse(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def _hidden(node: Node) -> bool:
    attrs = node.attrs
    if "hidden" in attrs or attrs.get("aria-hidden", "").strip().lower() == "true":
        return True
    style = attrs.get("style", "").replace(" ", "").lower()
    return "display:none" in style or "visibility:hidden" in style


def _inside(node: Node, tags: frozenset[str]) -> bool:
    parent = node.parent
    while parent is not None:
        if parent.tag in tags or parent.attrs.get("role", "").lower() == "main":
            return True
        parent = parent.parent
    return False


def _non_content(node: Node) -> bool:
    if node.tag in NON_CONTENT_TAGS:
        return True
    if node.attrs.get("role", "").strip().lower() in NON_CONTENT_ROLES:
        return True
    return node.tag in PAGE_CHROME_TAGS and not _inside(node, frozenset({"article", "main"}))


def _is_layout_table(table: Node) -> bool:
    for node in _iter(table):
        if node is not table and node.tag in ("table", "p", "div", "ul", "ol", "h1", "h2", "h3", "section"):
            return True
    return False


# --------------------------------------------------------------------------------------- renderer


class _Renderer:
    def __init__(self, max_sections: int, max_chars: int) -> None:
        self.sections: list[Section] = []
        self.buffer: list[str] = []
        self.max_sections = max_sections
        self.max_chars = max_chars
        self.total = 0
        self.discarded = 0
        self.removed = 0

    def emit(self, section: Section) -> None:
        if not section.text:
            return
        self.total += len(section.text)
        check_text_budget(self.total, self.max_chars)
        self.sections.append(section)
        if len(self.sections) > self.max_sections:
            raise ExtractionFailed("output_too_large", "The page has too many text blocks.")

    def flush(self, kind: SectionKind, level: int) -> None:
        if self.buffer:
            lines = [_collapse(line) for line in "".join(self.buffer).split("\n")]
            text = "\n".join(line for line in lines if line)
            self.buffer.clear()
            if text:
                self.emit(Section(kind, text, level=level))

    def render(self, root: Node) -> None:
        # Explicit stack of (item, kind, level): "item" is a node to open, a string, or a
        # ("flush", kind, level) marker that closes a block. No recursion.
        work: list[tuple[Any, SectionKind, int]] = [(root, SectionKind.PARAGRAPH, 0)]
        while work:
            item, kind, level = work.pop()
            if isinstance(item, str):
                self.buffer.append(item)
                continue
            if isinstance(item, tuple):  # flush marker
                self.flush(item[1], item[2])
                continue
            node: Node = item
            if node.tag in NEVER_RENDER:
                continue
            if node is not root and (_hidden(node) or _non_content(node)):
                self.removed += 1
                self.discarded += len(_collapse(_text(node)))
                continue
            tag = node.tag
            if tag == "br":
                self.buffer.append("\n")
                continue
            if tag in HEADINGS:
                self.flush(kind, level)
                self.emit(heading(_collapse(_text(node, skip=_hidden)), HEADINGS[tag]))
                continue
            if tag == "pre":
                self.flush(kind, level)
                text = _text(node, skip=_hidden).replace("\r\n", "\n").strip("\n")
                if text.strip():
                    self.emit(Section(SectionKind.PREFORMATTED, text))
                continue
            if tag == "table" and not _is_layout_table(node):
                self.flush(kind, level)
                self._table(node)
                continue
            child_kind, child_level = kind, level
            if tag in ("ul", "ol", "menu"):
                child_level = level + 1 if kind is SectionKind.LIST_ITEM or level else 1
                child_level = min(child_level, 9)
            elif tag == "li":
                child_kind = SectionKind.LIST_ITEM
                child_level = max(level, 1)
            elif tag == "blockquote":
                child_kind = SectionKind.QUOTE
            is_block = tag in BLOCK or tag in ("td", "th", "tr")
            if is_block:
                self.flush(kind, level)
                work.append((("flush", child_kind, child_level), child_kind, child_level))
            elif tag == "hr":
                self.flush(kind, level)
            for child in reversed(node.children):
                work.append((child, child_kind, child_level))
        self.flush(SectionKind.PARAGRAPH, 0)

    def _table(self, table: Node) -> None:
        rows: list[list[str]] = []
        caption = ""
        for node in _iter(table):
            if node.tag == "caption" and not caption:
                caption = _collapse(_text(node, skip=_hidden))
            if node.tag == "tr" and not _hidden(node):
                cells = [
                    _collapse(_text(cell, skip=_hidden))
                    for cell in node.children
                    if isinstance(cell, Node) and cell.tag in ("td", "th") and not _hidden(cell)
                ]
                if any(cells):
                    rows.append(cells)
        if caption:
            self.emit(Section(SectionKind.PARAGRAPH, caption))
        if rows:
            self.emit(Section(SectionKind.TABLE, "\n".join(" | ".join(r) for r in rows), rows=rows))


# --------------------------------------------------------------------------------------- metadata


def _content_type_charset(content_type: str | None) -> str | None:
    if not content_type:
        return None
    for param in content_type.split(";")[1:]:
        key, _, value = param.partition("=")
        if key.strip().lower() == "charset":
            return value.strip().strip("\"'") or None
    return None


def _valid_codec(name: str | None) -> str | None:
    if not name:
        return None
    try:
        info = codecs.lookup(name)
    except LookupError:
        return None
    # codecs.lookup also knows bytes-to-bytes and str-to-str codecs (base64, hex, zlib, rot13)
    # that cannot decode text: a page declaring one is treated like an unknown charset.
    return info.name if getattr(info, "_is_text_encoding", True) else None


def decode_html(data: bytes, content_type: str | None) -> tuple[str, str, list[str]]:
    """Decode with the declared charset (header, BOM, then meta), else UTF-8. Never guesses
    silently: undecodable bytes become U+FFFD and add the ``invalid_encoding`` warning."""
    warnings: list[str] = []
    if data.startswith(codecs.BOM_UTF8):
        charset, data = "utf-8", data[len(codecs.BOM_UTF8) :]
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        charset = "utf-16"
    else:
        declared = _content_type_charset(content_type)
        if declared is None:
            match = _META_CHARSET.search(data[:_SNIFF_BYTES])
            declared = match.group(1).decode("ascii", "replace") if match else None
        charset = _valid_codec(declared) or "utf-8"
        if declared and _valid_codec(declared) is None:
            warnings.append("unknown_charset")
    if charset in ("utf-7", "utf_7"):  # never decode UTF-7 (XSS-prone, never legitimate here)
        charset = "utf-8"
        warnings.append("unknown_charset")
    try:
        text = data.decode(charset, errors="strict")
    except (UnicodeDecodeError, LookupError):
        text = data.decode(charset if _valid_codec(charset) else "utf-8", errors="replace")
        warnings.append("invalid_encoding")
    return text, charset, warnings


def _parse_date(value: str) -> str | None:
    value = value.strip()
    if not value or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if not 1990 <= parsed.year <= 2100:
        return None
    return parsed.isoformat()


def _metadata(root: Node, context: ExtractionContext) -> tuple[dict[str, Any], list[str]]:
    meta: dict[str, Any] = {}
    warnings: list[str] = []
    named: dict[str, str] = {}
    title = ""
    canonical = ""
    lang = ""
    for node in _iter(root):
        if node.tag == "html" and not lang:
            lang = node.attrs.get("lang", "") or node.attrs.get("xml:lang", "")
        elif node.tag == "title" and not title and not _inside(node, frozenset({"svg"})):
            title = _collapse(_text(node))
        elif node.tag == "meta":
            key = (
                (node.attrs.get("name") or node.attrs.get("property") or node.attrs.get("itemprop") or "")
                .strip()
                .lower()
            )
            if key and key not in named:
                named[key] = node.attrs.get("content", "")
        elif node.tag == "link" and not canonical:
            rels = node.attrs.get("rel", "").lower().split()
            if "canonical" in rels:
                canonical = node.attrs.get("href", "").strip()
    title = title or _collapse(named.get("og:title", ""))
    if title:
        meta["title"] = title[:500]
    description = _collapse(named.get("description", "") or named.get("og:description", ""))
    if description:
        meta["description"] = description[:2000]
    author = _collapse(named.get("author", "") or named.get("article:author", ""))
    if author and not author.lower().startswith(("http://", "https://")):
        meta["author"] = author[:300]
    for key in _DATE_META:
        if key in named:
            parsed = _parse_date(named[key])
            if parsed:
                meta["published_at"] = parsed
                break
    header_lang = context.http_headers.get("content-language", "").split(",")[0].strip()
    for candidate in (lang.strip(), header_lang):
        if candidate and _LANG.match(candidate):
            meta["language"] = candidate.lower()
            break
    if canonical:
        resolved = urljoin(context.source_url or "", canonical)
        if resolved.startswith(("http://", "https://")) and len(resolved) <= 2048:
            meta["canonical_url"] = resolved  # the worker re-validates it against the crawl scope
    robots = named.get("robots", "").lower()
    if robots:
        meta["robots_meta"] = robots[:200]
        if "noindex" in robots:
            warnings.append("robots_noindex")
    http = {
        key: context.http_headers[key]
        for key in ("content-type", "content-language", "last-modified", "etag")
        if context.http_headers.get(key)
    }
    if http:
        meta["http"] = http
    return meta, warnings


def _select_main(root: Node) -> tuple[Node | None, Node | None, str]:
    body = None
    main = None
    articles: list[Node] = []
    for node in _iter(root):
        if node.tag == "body" and body is None:
            body = node
        elif main is None and (node.tag == "main" or node.attrs.get("role", "").lower() == "main"):
            if not _hidden(node):
                main = node
        elif node.tag == "article" and not _hidden(node):
            articles.append(node)
    if main is not None:
        return main, body, "main"
    top_articles = [a for a in articles if not _inside(a, frozenset({"article"}))]
    if len(top_articles) == 1:
        return top_articles[0], body, "article"
    return None, body, "body"


class HtmlExtractor(Extractor):
    format = InputFormat.HTML
    name = "html-stdlib"
    version = "1.0"

    @property
    def engine(self) -> str:
        return "python html.parser"

    def validate_input(self, path: Path, context: ExtractionContext) -> None:
        super().validate_input(path, context)
        media_type = (context.content_type or "").split(";")[0].strip().lower()
        if media_type not in _HTML_TYPES:
            raise ExtractionFailed("unsupported_content_type", "Only text/html pages are extracted.")

    def extract(self, path: Path, context: ExtractionContext) -> ExtractionResult:
        self.validate_input(path, context)
        limits = context.limits
        text, charset, warnings = decode_html(path.read_bytes(), context.content_type)
        builder = TreeBuilder(limits.max_html_nodes)
        try:
            builder.feed(text)
            builder.close()
        except ExtractionFailed:
            raise
        except (AssertionError, ValueError, IndexError, RecursionError):
            raise ExtractionFailed("malformed_html", "The page could not be parsed.") from None
        del text
        root = builder.root
        metadata, meta_warnings = _metadata(root, context)
        warnings.extend(meta_warnings)
        if builder.truncated_depth:
            warnings.append("html_depth_truncated")

        main, body, strategy = _select_main(root)
        container = body or root
        renderer = _Renderer(limits.max_sections, limits.max_text_chars)
        if main is not None:
            renderer.render(main)
            chosen = renderer.total
            if chosen < MAIN_MIN_CHARS:
                whole = _Renderer(limits.max_sections, limits.max_text_chars)
                whole.render(container)
                if whole.total and chosen < MAIN_MIN_SHARE * whole.total:
                    renderer, strategy = whole, "body"
                    warnings.append("main_content_too_small")
        else:
            renderer.render(container)
            warnings.append("main_content_fallback")

        metadata.update(
            {
                "charset": charset,
                "content_strategy": strategy,
                "removed_elements": renderer.removed,
                "discarded_chars": renderer.discarded,
            }
        )
        if context.source_url:
            metadata["source_url"] = context.source_url
        result = self._result(join_sections(renderer.sections), renderer.sections, metadata=metadata)
        for code in warnings:
            result.warn(code)
        if not renderer.sections:
            result.status = ExtractionStatus.EMPTY
        return result
