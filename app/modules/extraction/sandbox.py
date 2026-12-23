"""The extraction sandbox: the child process that parses one untrusted input.

Started by ``runner.run_sandboxed`` as ``python -E -s -m app.modules.extraction.sandbox
<request.json>``, with a minimal environment, no stdin, discarded stdout/stderr, and a hard
wall-clock timeout enforced by the parent (which kills the process).

Inside the child, before any input is read:

* on POSIX, resource limits are applied: address space (memory), CPU seconds, maximum written
  file size, no core dumps; Windows has no ``resource`` module, so there only the parent's
  timeout and output-size checks apply (documented limitation);
* sockets are disabled for the whole process (parsers never need the network);
* nothing here imports settings, the database or storage: the child only sees the input file
  path, the extraction context and the output path in the request file.

The child writes exactly one JSON document to the output path: either ``{"ok": true, ...}``
with the extraction result, or ``{"ok": false, "error": {code, message, retryable}}``. Raw text
is never printed or logged.
"""

import json
import socket
import sys
from pathlib import Path
from typing import Any

from app.modules.extraction.types import ExtractionContext, ExtractionFailed, ExtractionLimits, InputFormat

EXIT_OK = 0
EXIT_BAD_REQUEST = 2


def apply_limits(memory_mb: int, cpu_seconds: int, max_output_bytes: int) -> bool:
    """Apply POSIX rlimits to this process. Returns False where unsupported (Windows)."""
    try:
        import resource
    except ImportError:
        return False
    memory = memory_mb * 1024 * 1024
    for name, value in (
        ("RLIMIT_AS", memory),
        ("RLIMIT_CPU", cpu_seconds),
        ("RLIMIT_FSIZE", max_output_bytes),
        ("RLIMIT_CORE", 0),
    ):
        limit = getattr(resource, name, None)
        if limit is None:
            continue
        _, hard = resource.getrlimit(limit)
        soft = value if hard == resource.RLIM_INFINITY else min(value, hard)
        resource.setrlimit(limit, (soft, hard if hard != resource.RLIM_INFINITY else soft))
    return True


def _no_network(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("network access is disabled in the extraction sandbox")


def disable_network() -> None:
    socket.socket = _no_network  # type: ignore[assignment, misc]
    socket.create_connection = _no_network  # type: ignore[assignment]
    socket.getaddrinfo = _no_network  # type: ignore[assignment]


def run_request(request: dict[str, Any]) -> dict[str, Any]:
    """Extract, normalise and assess one input; never raises for content problems."""
    from app.modules.extraction.extractors import get_extractor
    from app.modules.extraction.normalize import normalize
    from app.modules.extraction.quality import assess

    ctx = request["context"]
    limits = ExtractionLimits(**request.get("limits", {}))
    context = ExtractionContext(
        format=InputFormat(ctx["format"]),
        input_sha256=ctx["input_sha256"],
        input_size=int(ctx["input_size"]),
        content_type=ctx.get("content_type"),
        source_url=ctx.get("source_url"),
        http_headers=dict(ctx.get("http_headers") or {}),
        limits=limits,
    )
    try:
        extractor = get_extractor(context.format)
        result = extractor.extract(Path(request["input_path"]), context)
        normalized = normalize(result)
        quality = assess(
            result, normalized, input_size=context.input_size, max_text_chars=limits.max_text_chars
        )
        return {
            "ok": True,
            "status": result.status.value,
            "extractor": result.extractor,
            "extractor_version": result.extractor_version,
            "engine": result.engine,
            "extracted_at": result.extracted_at,
            "page_count": result.page_count,
            "raw_text": result.raw_text,
            "normalized_text": normalized.text,
            "normalized": normalized.summary(),
            "sections": [section.to_dict() for section in result.sections],
            "metadata": extractor.get_metadata(result),
            "report": extractor.get_extraction_report(result),
            "quality": quality,
        }
    except ExtractionFailed as exc:
        return {"ok": False, "error": {"code": exc.code, "message": exc.message, "retryable": exc.retryable}}
    except MemoryError:
        return {"ok": False, "error": {"code": "memory_limit", "message": "Memory limit exceeded."}}
    except RecursionError:
        message = "The input is too deeply nested."
        return {"ok": False, "error": {"code": "malformed_input", "message": message}}


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        return EXIT_BAD_REQUEST
    request = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    sandbox = request.get("sandbox", {})
    apply_limits(
        int(sandbox.get("memory_mb", 1024)),
        int(sandbox.get("cpu_seconds", 120)),
        int(sandbox.get("max_output_bytes", 256 * 1024 * 1024)),
    )
    disable_network()
    outcome = run_request(request)
    output = Path(request["output_path"])
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(outcome, handle, ensure_ascii=False, separators=(",", ":"))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv))
