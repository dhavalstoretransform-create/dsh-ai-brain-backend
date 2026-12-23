"""Sandbox child that allocates without bound (POSIX memory-limit test only)."""

import json
import sys
from pathlib import Path

from app.modules.extraction import sandbox


def main(argv: list[str]) -> int:
    request = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    limits = request["sandbox"]
    sandbox.apply_limits(limits["memory_mb"], limits["cpu_seconds"], limits["max_output_bytes"])
    try:
        hog = [bytearray(64 * 1024 * 1024) for _ in range(1000)]
        del hog
        outcome = {"ok": True}
    except MemoryError:
        outcome = {"ok": False, "error": {"code": "memory_limit", "message": "Memory limit exceeded."}}
    Path(request["output_path"]).write_text(json.dumps(outcome), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
