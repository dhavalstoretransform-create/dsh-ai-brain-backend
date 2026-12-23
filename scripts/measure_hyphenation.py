"""Measure line-break hyphenation in stored extractions (Stage 3.8.2, D1). Read-only.

Usage (from the backend folder, virtual environment active):

    python -m scripts.measure_hyphenation [--root storage]

Reads ``<root>/extractions/*/`` from local storage (``STORAGE_LOCAL_ROOT``): each extraction's
metadata JSON for its input format, and its text files (raw and normalised; stored names are
content hashes, so both are counted together). Prints counts per format
and in total. Never prints document text or words, never writes anything, never connects to a
database or network.
"""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from app.core.config import get_settings
from app.modules.extraction.hyphenation import HyphenationStats, measure


def _texts(folder: Path) -> tuple[str, list[str]]:
    """(input format, text files) for one extraction folder."""
    fmt, texts = "unknown", []
    for path in sorted(folder.iterdir()):
        if path.suffix == ".json":
            fmt = (
                json.loads(path.read_text(encoding="utf-8")).get("provenance", {}).get("input_format") or fmt
            )
        elif path.suffix == ".txt":
            texts.append(path.read_text(encoding="utf-8", errors="replace"))
    return fmt, texts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=get_settings().STORAGE_LOCAL_ROOT)
    root = Path(parser.parse_args().root) / "extractions"
    if not root.is_dir():
        print(f"no extractions under {root}")
        return 1
    per_format: dict[str, HyphenationStats] = defaultdict(HyphenationStats)
    counts: dict[str, int] = defaultdict(int)
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        fmt, texts = _texts(folder)
        counts[fmt] += 1
        for text in texts:
            per_format[fmt].add(measure(text))
    print(f"extractions by input format: {dict(counts)}")
    for fmt, stats in sorted(per_format.items()):
        print(f"{fmt:8} {json.dumps(stats.as_dict())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
