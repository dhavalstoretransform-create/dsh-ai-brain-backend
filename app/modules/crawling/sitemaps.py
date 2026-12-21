"""Sitemap parsing (sitemaps.org protocol) with a hardened XML parser.

Security:
* Stdlib expat with every DTD feature refused: any ``<!DOCTYPE`` aborts parsing, so no
  external entity (XXE), parameter entity or entity expansion ("billion laughs") can run.
  ``SetParamEntityParsing(NEVER)`` and an ``ExternalEntityRefHandler`` that raises add depth.
* Size limits are applied by the fetcher before parsing (compressed bytes on the wire and the
  decompressed body, see ``fetcher.BoundedDecoder``); ``.xml.gz`` files are decompressed with
  ``gunzip_bounded`` under the same cap.
* At most ``SITEMAP_MAX_ENTRIES`` ``<loc>`` values per file; ``<loc>`` longer than 2048
  characters is skipped. Only ``<urlset>`` and ``<sitemapindex>`` roots are accepted.
* This module only extracts strings. Every URL is then checked by ``CrawlScope.check`` (domain
  allowlist, SSRF structure rules, patterns), and child sitemaps are fetched only through
  ``SafeFetcher`` with nesting and file-count limits enforced by the worker.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from xml.parsers import expat

from app.modules.crawling import constants as c

_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
_SEP = "}"


class SitemapKind(StrEnum):
    URLSET = "urlset"
    INDEX = "sitemapindex"


class SitemapError(Exception):
    """The document is not an acceptable sitemap. ``code`` is safe to log and show."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(slots=True)
class Sitemap:
    kind: SitemapKind
    locations: list[str] = field(default_factory=list)
    truncated: bool = False  # more entries than allowed: the rest were ignored


def _local(name: str) -> str:
    """Local name of an element in the sitemap namespace (or no namespace); "" otherwise."""
    if _SEP not in name:
        return name
    namespace, local = name.rsplit(_SEP, 1)
    return local if namespace == _NS else ""


def parse_sitemap(data: bytes, *, max_entries: int = c.SITEMAP_MAX_ENTRIES) -> Sitemap:
    parser = expat.ParserCreate(namespace_separator=_SEP)
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def refuse(*_: object) -> None:
        raise SitemapError("doctype_not_allowed")

    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.UnparsedEntityDeclHandler = refuse
    parser.NotationDeclHandler = refuse
    parser.ExternalEntityRefHandler = refuse  # type: ignore[assignment]

    state: dict[str, object] = {"kind": None, "depth": 0, "in_loc": False}
    result: list[str] = []
    buffer: list[str] = []
    truncated = False

    def start(name: str, _attrs: dict[str, str]) -> None:
        local = _local(name)
        depth = int(state["depth"])  # type: ignore[arg-type]
        if depth == 0:
            if local not in (SitemapKind.URLSET, SitemapKind.INDEX):
                raise SitemapError("not_a_sitemap")
            state["kind"] = SitemapKind(local)
        elif local == "loc" and depth == 2:
            state["in_loc"] = True
            buffer.clear()
        state["depth"] = depth + 1
        if depth > 8:
            raise SitemapError("too_deep")

    def end(name: str) -> None:
        nonlocal truncated
        state["depth"] = int(state["depth"]) - 1  # type: ignore[arg-type]
        if _local(name) == "loc" and state["in_loc"]:
            state["in_loc"] = False
            value = "".join(buffer).strip()
            if value and len(value) <= 2048:
                if len(result) >= max_entries:
                    truncated = True
                    raise _Stop
                result.append(value)

    def chars(text: str) -> None:
        if state["in_loc"]:
            buffer.append(text)
            if sum(len(b) for b in buffer) > 4096:
                raise SitemapError("loc_too_long")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    try:
        parser.Parse(data, True)
    except _Stop:
        pass
    except expat.ExpatError:
        raise SitemapError("malformed_xml") from None
    if state["kind"] is None:
        raise SitemapError("not_a_sitemap")
    return Sitemap(kind=state["kind"], locations=result, truncated=truncated)  # type: ignore[arg-type]


class _Stop(Exception):
    pass
