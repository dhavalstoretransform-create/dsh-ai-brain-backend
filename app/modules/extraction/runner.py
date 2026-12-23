"""Parent side of the extraction sandbox: start, bound and read one child process.

The worker never parses untrusted content in its own process. ``run_sandboxed`` copies nothing:
it passes the path of an already integrity-checked temporary file, waits at most ``timeout``
seconds (then kills the child), checks the size of the child's output before reading it, and
turns every failure into ``ExtractionFailed`` with a stable code.
"""

import asyncio
import contextlib
import json
import os
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.modules.extraction.types import ExtractionContext, ExtractionFailed

PROJECT_ROOT = Path(__file__).resolve().parents[3]
_OUTPUT_OVERHEAD = 16 * 1024 * 1024


@dataclass(slots=True)
class SandboxLimits:
    timeout_seconds: float = 120.0
    memory_mb: int = 1024
    cpu_seconds: int = 120

    def max_output_bytes(self, max_text_chars: int) -> int:
        # raw + normalised text + sections, up to 4 UTF-8 bytes per character, plus metadata
        return max_text_chars * 4 * 3 + _OUTPUT_OVERHEAD


def _child_env() -> dict[str, str]:
    env = {"PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    if os.name == "nt":  # needed by the Windows runtime (random, crypto); carries no secrets
        for key in ("SYSTEMROOT", "SystemRoot", "WINDIR"):
            if key in os.environ:
                env[key] = os.environ[key]
    return env


async def _kill(process: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(process.wait(), timeout=10)


async def run_sandboxed(
    input_path: Path,
    context: ExtractionContext,
    limits: SandboxLimits,
    *,
    module: str = "app.modules.extraction.sandbox",
) -> dict[str, Any]:
    """Run one extraction in a child process; return its successful result dictionary."""
    max_output = limits.max_output_bytes(context.limits.max_text_chars)
    with tempfile.TemporaryDirectory(prefix="dsh-extract-") as workdir:
        request_path = Path(workdir) / "request.json"
        output_path = Path(workdir) / "result.json"
        request = {
            "input_path": str(input_path),
            "output_path": str(output_path),
            "context": {
                "format": context.format.value,
                "input_sha256": context.input_sha256,
                "input_size": context.input_size,
                "content_type": context.content_type,
                "source_url": context.source_url,
                "http_headers": context.http_headers,
            },
            "limits": asdict(context.limits),
            "sandbox": {
                "memory_mb": limits.memory_mb,
                "cpu_seconds": limits.cpu_seconds,
                "max_output_bytes": max_output,
            },
        }
        request_path.write_text(json.dumps(request), encoding="utf-8")
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-E",
            "-s",
            "-m",
            module,
            str(request_path),
            cwd=str(PROJECT_ROOT),
            env=_child_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=os.name != "nt",
        )
        try:
            returncode = await asyncio.wait_for(process.wait(), timeout=limits.timeout_seconds)
        except TimeoutError:
            await _kill(process)
            raise ExtractionFailed("timeout", "Extraction took longer than allowed.") from None
        except asyncio.CancelledError:
            await _kill(process)
            raise
        if returncode != 0 or not output_path.exists():
            # Killed by a resource limit (SIGKILL / SIGXCPU) or crashed: no partial output is used.
            if returncode in (-9, -24, 137, 152):
                raise ExtractionFailed("resource_limit", "Extraction exceeded its resource limits.")
            raise ExtractionFailed("extractor_crashed", "The extractor stopped unexpectedly.", retryable=True)
        size = output_path.stat().st_size
        if size > max_output:
            raise ExtractionFailed("output_too_large", "The extraction output exceeds the allowed size.")
        try:
            outcome = json.loads(output_path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ExtractionFailed("extractor_crashed", "The extractor output was unreadable.") from None
    if not isinstance(outcome, dict):
        raise ExtractionFailed("extractor_crashed", "The extractor output was unreadable.")
    if not outcome.get("ok"):
        error = outcome.get("error") or {}
        raise ExtractionFailed(
            str(error.get("code") or "extraction_failed")[:64],
            str(error.get("message") or "")[:500],
            retryable=bool(error.get("retryable")),
        )
    return outcome
