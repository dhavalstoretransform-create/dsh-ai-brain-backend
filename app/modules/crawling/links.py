"""Link and basic-metadata discovery from HTML (stdlib ``html.parser``, no script execution).

Extracts only:
* ``<a href>`` and ``<area href>`` targets (``rel="nofollow"`` links are skipped);
* ``<base href>`` (used for resolution only when it is itself in scope; otherwise ignored);
* ``<link rel="canonical">`` (reported as a hint: never followed in place of the page URL and
  stored only when it is in scope);
* ``<meta name="robots">`` ``nofollow`` / ``noindex``;
* the ``<title>`` text, truncated.

No other content is extracted or stored. Resolving, normalising, fragment removal and scope
checks are done by ``CrawlScope.check``; this parser only collects raw attribute values, at most
``MAX_LINKS_PER_PAGE`` of them.
"""

from dataclasses import dataclass, field
from html.parser import HTMLParser

from app.modules.crawling import constants as c

HTML_TYPES = ("text/html", "application/xhtml+xml")


def is_html(content_type: str | None) -> bool:
    if not content_type:
        return False
    return content_type.split(";", 1)[0].strip().lower() in HTML_TYPES


@dataclass(slots=True)
class PageLinks:
    links: list[str] = field(default_factory=list)
    base: str | None = None
    canonical: str | None = None
    title: str | None = None
    nofollow: bool = False
    noindex: bool = False
    truncated: bool = False


class _LinkParser(HTMLParser):
    def __init__(self, max_links: int):
        super().__init__(convert_charrefs=True)
        self.result = PageLinks()
        self._max = max_links
        self._in_title = False
        self._title: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k.lower(): (v or "") for k, v in attrs}
        if tag in ("a", "area"):
            href = values.get("href", "").strip()
            rel = values.get("rel", "").lower().split()
            if href and "nofollow" not in rel:
                if len(self.result.links) >= self._max:
                    self.result.truncated = True
                else:
                    self.result.links.append(href)
        elif tag == "base" and self.result.base is None and values.get("href"):
            self.result.base = values["href"].strip()
        elif tag == "link" and "canonical" in values.get("rel", "").lower().split():
            if self.result.canonical is None and values.get("href"):
                self.result.canonical = values["href"].strip()
        elif tag == "meta" and values.get("name", "").lower() in ("robots", "dsh-ai-brain-crawler"):
            directives = {d.strip() for d in values.get("content", "").lower().split(",")}
            self.result.nofollow |= bool(directives & {"nofollow", "none"})
            self.result.noindex |= bool(directives & {"noindex", "none"})
        elif tag == "title" and self.result.title is None:
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._in_title:
            self._in_title = False
            title = " ".join("".join(self._title).split())
            self.result.title = title[: c.MAX_TITLE_LENGTH] or None

    def handle_data(self, data: str) -> None:
        if self._in_title and sum(len(t) for t in self._title) < c.MAX_TITLE_LENGTH * 4:
            self._title.append(data)


def extract_links(
    body: bytes, content_type: str | None = None, *, max_links: int = c.MAX_LINKS_PER_PAGE
) -> PageLinks:
    charset = "utf-8"
    if content_type and "charset=" in content_type.lower():
        charset = (
            content_type.lower().split("charset=", 1)[1].split(";", 1)[0].strip().strip("\"'") or "utf-8"
        )
    try:
        text = body.decode(charset, errors="replace")
    except LookupError:  # unknown charset name
        text = body.decode("utf-8", errors="replace")
    parser = _LinkParser(max_links)
    parser.feed(text)
    parser.close()
    return parser.result
