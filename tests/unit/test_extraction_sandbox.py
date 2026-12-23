"""Stage 3.5 sandbox: extraction runs in a bounded child process (timeout, output size, no
network, minimal environment, stable error codes)."""

import sys
from pathlib import Path

import pytest

from app.modules.extraction import sandbox
from app.modules.extraction.runner import SandboxLimits, _child_env, run_sandboxed
from app.modules.extraction.types import ExtractionFailed, ExtractionLimits, InputFormat
from tests.extraction_files import build_docx, build_pdf, context, docx_with_doctype, write

pytestmark = pytest.mark.anyio
PROBE = "tests.sandbox_probe"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def probe(tmp_path: Path, mode: str, *, wall_seconds: float = 30.0, max_text_chars: int = 10_000_000):
    data = mode.encode()
    path = write(tmp_path, "input.txt", data)
    ctx = context(data, InputFormat.TXT, limits=ExtractionLimits(max_text_chars=max_text_chars))
    return await run_sandboxed(path, ctx, SandboxLimits(timeout_seconds=wall_seconds), module=PROBE)


async def expect_failure(tmp_path: Path, mode: str, **kwargs) -> ExtractionFailed:
    with pytest.raises(ExtractionFailed) as caught:
        await probe(tmp_path, mode, **kwargs)
    return caught.value


@pytest.mark.parametrize(
    ("name", "data", "fmt", "content_type", "status"),
    [
        ("a.txt", b"Hello sandbox.\n\nSecond paragraph.", InputFormat.TXT, None, "succeeded"),
        ("a.html", b"<main><h1>T</h1><p>Body</p></main>", InputFormat.HTML, "text/html", "succeeded"),
        ("a.pdf", build_pdf(["PDF text in a child process"]), InputFormat.PDF, None, "succeeded"),
        ("a.docx", build_docx(), InputFormat.DOCX, None, "succeeded"),
    ],
)
async def test_real_sandbox_extracts_every_format(tmp_path, name, data, fmt, content_type, status) -> None:
    path = write(tmp_path, name, data)
    outcome = await run_sandboxed(path, context(data, fmt, content_type=content_type), SandboxLimits())
    assert outcome["ok"] is True and outcome["status"] == status
    assert outcome["raw_text"] and outcome["normalized_text"]
    assert outcome["normalized"]["normalizer_version"]
    assert outcome["quality"]["quality_version"]
    assert outcome["extractor"] == fmt.value


async def test_real_sandbox_reports_extractor_failures_with_codes(tmp_path: Path) -> None:
    data = docx_with_doctype()
    path = write(tmp_path, "evil.docx", data)
    with pytest.raises(ExtractionFailed) as caught:
        await run_sandboxed(path, context(data, InputFormat.DOCX), SandboxLimits())
    assert caught.value.code == "xml_doctype" and caught.value.retryable is False


async def test_timeout_kills_the_child(tmp_path: Path) -> None:
    error = await expect_failure(tmp_path, "sleep", wall_seconds=2)
    assert error.code == "timeout" and error.retryable is False


async def test_crashed_child_is_retryable(tmp_path: Path) -> None:
    error = await expect_failure(tmp_path, "crash")
    assert error.code == "extractor_crashed" and error.retryable is True


@pytest.mark.parametrize("mode", ["garbage", "not_object"])
async def test_unreadable_output_is_rejected(tmp_path: Path, mode: str) -> None:
    assert (await expect_failure(tmp_path, mode)).code == "extractor_crashed"


async def test_oversized_output_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Allowed output = text budget * 12 bytes + overhead; drop the overhead so a 3 MB result
    # exceeds the limit for a 10k-character budget. The runner must refuse it unread.
    monkeypatch.setattr("app.modules.extraction.runner._OUTPUT_OVERHEAD", 0)
    error = await expect_failure(tmp_path, "big", max_text_chars=10_000)
    assert error.code == "output_too_large"


async def test_child_error_codes_are_bounded(tmp_path: Path) -> None:
    error = await expect_failure(tmp_path, "error")
    assert len(error.code) == 64 and error.retryable is True


async def test_child_gets_a_minimal_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:not-a-real-password@db/x")
    monkeypatch.setenv("SECRET_KEY", "not-a-real-secret")
    outcome = await probe(tmp_path, "env")
    leaked = {"DATABASE_URL", "SECRET_KEY", "QDRANT_API_KEY", "POSTGRES_PASSWORD"} & set(outcome["env"])
    assert leaked == set()
    assert set(_child_env()) <= {
        "PYTHONIOENCODING",
        "PYTHONDONTWRITEBYTECODE",
        "SYSTEMROOT",
        "SystemRoot",
        "WINDIR",
    }


async def test_network_is_disabled_in_the_child(tmp_path: Path) -> None:
    outcome = await probe(tmp_path, "network")
    assert "network access is disabled" in outcome["network"]


@pytest.mark.skipif(sys.platform != "win32", reason="checks the Windows fallback")
def test_rlimits_are_reported_unavailable_on_windows() -> None:
    assert sandbox.apply_limits(1024, 60, 1024 * 1024) is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX resource limits are not available on Windows")
async def test_memory_limit_stops_runaway_parsing(tmp_path: Path) -> None:
    data = b"x" * 64
    path = write(tmp_path, "input.txt", data)
    limits = SandboxLimits(memory_mb=128)
    ctx = context(data, InputFormat.TXT, limits=ExtractionLimits(max_text_chars=10**9))
    # 128 MiB address space is not enough to even start an interpreter with these imports, or
    # the parse fails with MemoryError: either way a stable, non-retryable code comes back.
    with pytest.raises(ExtractionFailed) as caught:
        await run_sandboxed(path, ctx, limits, module="tests.sandbox_probe_memory")
    assert caught.value.code in {"memory_limit", "resource_limit", "extractor_crashed"}


def test_run_request_turns_failures_into_codes(tmp_path: Path) -> None:
    data = b"caf\xe9"
    path = write(tmp_path, "bad.txt", data)
    request = {
        "input_path": str(path),
        "context": {"format": "txt", "input_sha256": "0" * 64, "input_size": len(data)},
        "limits": {},
    }
    outcome = sandbox.run_request(request)
    assert outcome == {
        "ok": False,
        "error": {"code": "invalid_encoding", "message": "The text is not valid UTF-8.", "retryable": False},
    }
