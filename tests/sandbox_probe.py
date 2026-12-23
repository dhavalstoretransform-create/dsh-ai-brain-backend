"""A stand-in sandbox child for the runner tests: misbehaves on request.

Started exactly like ``app.modules.extraction.sandbox`` (``python -E -s -m tests.sandbox_probe
<request.json>``). The input file's content selects the behaviour.
"""

import json
import os
import socket
import sys
import time
from pathlib import Path

from app.modules.extraction import sandbox


def main(argv: list[str]) -> int:
    request = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    mode = Path(request["input_path"]).read_text(encoding="utf-8").strip()
    output = Path(request["output_path"])
    if mode == "sleep":
        time.sleep(60)
    elif mode == "crash":
        return 3
    elif mode == "garbage":
        output.write_bytes(b"\x00not json")
    elif mode == "not_object":
        output.write_text("[1, 2]", encoding="utf-8")
    elif mode == "big":
        output.write_text('{"ok": true, "raw_text": "' + "x" * 3_000_000 + '"}', encoding="utf-8")
    elif mode == "env":
        output.write_text(json.dumps({"ok": True, "env": sorted(os.environ)}), encoding="utf-8")
    elif mode == "network":
        sandbox.disable_network()
        try:
            socket.create_connection(("127.0.0.1", 9))
            result = "connected"
        except OSError as exc:
            result = str(exc)
        output.write_text(json.dumps({"ok": True, "network": result}), encoding="utf-8")
    elif mode == "error":
        output.write_text(
            json.dumps({"ok": False, "error": {"code": "x" * 200, "message": "m", "retryable": True}}),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
