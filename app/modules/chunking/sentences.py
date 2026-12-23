"""Conservative sentence boundaries (no NLP model, no network).

A boundary is placed after ``.``, ``!``, ``?`` or ``…`` (optionally followed by closing quotes or
brackets) and whitespace, when the next text starts like a sentence (capital letter, digit,
opening quote or bracket). Common abbreviations and single-letter initials never end a
sentence. When unsure, no boundary is placed: a sentence that is too long is split later at
token boundaries, which is safer than breaking text mid-thought.
"""

import re

_END = re.compile(r"[.!?\u2026]+[\"'\u201d\u2019)\]]*(?=\s)")
_NEXT_START = re.compile(r"\s+([\"'\u201c\u2018(\[]*[A-Z0-9\u00c0-\u00d6\u00d8-\u00de])")
_ABBREVIATIONS = frozenset(
    {
        "dr", "mr", "mrs", "ms", "prof", "sr", "jr", "st", "mt", "vs", "etc", "e.g", "i.e", "cf",
        "fig", "figs", "no", "nos", "vol", "vols", "p", "pp", "approx", "inc", "ltd", "co", "corp",
        "dept", "est", "u.s", "u.k", "a.m", "p.m", "jan", "feb", "mar", "apr", "jun", "jul", "aug",
        "sep", "sept", "oct", "nov", "dec", "mon", "tue", "wed", "thu", "fri", "sat", "sun",
    }
)  # fmt: skip


def sentence_ranges(text: str, start: int = 0, end: int | None = None) -> list[tuple[int, int]]:
    """Sentence ranges ``[(start, end), …]`` covering ``text[start:end]`` without whitespace at
    either end of a range; together they cover every non-whitespace character exactly once."""
    end = len(text) if end is None else end
    ranges: list[tuple[int, int]] = []
    cursor = start
    for match in _END.finditer(text, start, end):
        boundary = match.end()
        nxt = _NEXT_START.match(text, boundary, end)
        if nxt is None:
            continue
        word = re.search(r"([\w.]+)[.!?…]*$", text[max(cursor, boundary - 40) : match.start() + 1])
        token = (word.group(1) if word else "").rstrip(".").lower()
        if text[match.start()] == "." and (token in _ABBREVIATIONS or (len(token) == 1 and token.isalpha())):
            continue
        ranges.append((cursor, boundary))
        cursor = nxt.start(1)
    ranges.append((cursor, end))
    return [r for r in (_trim(text, s, e) for s, e in ranges) if r is not None]


def _trim(text: str, start: int, end: int) -> tuple[int, int] | None:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return (start, end) if start < end else None
