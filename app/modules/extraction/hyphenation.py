"""Measure line-break hyphenation in extracted text (Stage 3.8.2, decision D1). Read-only.

Nothing here changes normalised text: the normaliser keeps every line-end hyphen. This module
only counts, so the owner can decide whether a rejoin rule is worth its false positives
("well-\\nknown" is a real compound; "infor-\\nmation" is a layout artefact).

A *candidate* is a line that ends with a letter and "-" followed by a line starting with a letter.
Each lowercase-lowercase candidate is classified by evidence elsewhere in the same text:

* ``joined_elsewhere``: the joined word ("information") occurs elsewhere: rejoining is likely right;
* ``hyphenated_elsewhere``: the hyphenated word ("well-known") occurs inside a line elsewhere:
  rejoining would likely be wrong;
* ``both`` / ``no_evidence``.

The result holds counts only, never words or text, so it can be logged or reported safely.
"""

import re
from dataclasses import asdict, dataclass

_CANDIDATE = re.compile(r"(\w*[^\W\d_])-\n([^\W\d_]\w*)")
_WORD = re.compile(r"[^\W\d_][\w-]*[^\W\d_]|[^\W\d_]")


@dataclass(slots=True)
class HyphenationStats:
    line_count: int = 0
    candidates: int = 0  # letter-hyphen line end followed by a letter
    lower_lower: int = 0  # what the deferred D1 rule would rejoin
    capitalised_continuation: int = 0  # "Anglo-\nSaxon": never rejoined by the D1 rule
    joined_elsewhere: int = 0
    hyphenated_elsewhere: int = 0
    both: int = 0
    no_evidence: int = 0

    def add(self, other: "HyphenationStats") -> None:
        for name, value in asdict(other).items():
            setattr(self, name, getattr(self, name) + value)

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


def measure(text: str) -> HyphenationStats:
    stats = HyphenationStats(line_count=text.count("\n") + (1 if text and not text.endswith("\n") else 0))
    matches = list(_CANDIDATE.finditer(text))
    if not matches:
        return stats
    inline = _CANDIDATE.sub(" ", text)  # words of the text with the candidates removed
    words = {w.lower() for w in _WORD.findall(inline)}
    for match in matches:
        head, tail = match.group(1), match.group(2)
        stats.candidates += 1
        if not (head[-1].islower() and tail[0].islower()):
            stats.capitalised_continuation += 1
            continue
        stats.lower_lower += 1
        joined = (head + tail).lower() in words
        hyphenated = f"{head}-{tail}".lower() in words
        if joined and hyphenated:
            stats.both += 1
        elif joined:
            stats.joined_elsewhere += 1
        elif hyphenated:
            stats.hyphenated_elsewhere += 1
        else:
            stats.no_evidence += 1
    return stats
