"""Stage 3.8.3: the query embedding service as a real process, and the API process boundary.

The service runs ``python -m app.workers.query_embedder`` with the deterministic fake provider
(1024 dimensions, no model download), on a free loopback port. The API-side client talks to it
over HTTP exactly as the API will.
"""

import math
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.core.exceptions import InvalidInputError
from app.integrations.query_embedding import QueryEmbeddingClient, QueryEmbeddingError

pytestmark = pytest.mark.anyio

TOKEN = "process-test-service-token-0123456789-abcdefgh"
MODEL = "fake-embedding-1024"
SECRET_QUERY = "confidential salary question for jane doe"
WINDOWS = sys.platform == "win32"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def service_env(port: int, **overrides: str) -> dict[str, str]:
    env = dict(os.environ)  # the test-safe environment set by tests/conftest.py
    env.update(
        {
            "APP_ENV": "test",
            "LOG_LEVEL": "INFO",
            "EMBEDDING_PROVIDER": "fake",
            "EMBEDDING_MODEL": MODEL,
            "EMBEDDING_DIMENSIONS": "1024",
            "EMBEDDING_MODEL_REVISION": "",
            "QUERY_EMBEDDING_SERVICE_TOKEN": TOKEN,
            "QUERY_EMBEDDING_PORT": str(port),
            "PYTHONUNBUFFERED": "1",
        }
    )
    env.update(overrides)
    return env


def start(env: dict[str, str], log: Path) -> subprocess.Popen[bytes]:
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0  # type: ignore[attr-defined]
    return subprocess.Popen(
        [sys.executable, "-m", "app.workers.query_embedder"],
        env=env,
        stdout=log.open("wb"),
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )


# After a graceful shutdown uvicorn re-raises the signal it caught, so the exit status is the
# signal's default one (3 for CTRL_BREAK on Windows, -SIGTERM on POSIX), not a crash.
SIGNAL_EXIT = {3} if WINDOWS else {-signal.SIGTERM, 0}


def stop_gracefully(process: subprocess.Popen[bytes], timeout: float = 20) -> int:
    process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)  # type: ignore[attr-defined]
    return process.wait(timeout)


def wait_ready(port: int, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = httpx.get(
                f"http://127.0.0.1:{port}/internal/v1/ready",
                headers={"Authorization": f"Bearer {TOKEN}"},
                timeout=2,
            )
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise AssertionError("the service did not become ready")


@pytest.fixture
def service(tmp_path: Path) -> Iterator[tuple[int, subprocess.Popen[bytes], Path]]:
    port = free_port()
    log = tmp_path / "service.log"
    process = start(service_env(port), log)
    try:
        wait_ready(port)
        yield port, process, log
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(10)


def client(port: int, **overrides: object) -> QueryEmbeddingClient:
    values: dict[str, object] = {
        "base_url": f"http://127.0.0.1:{port}",
        "token": SecretStr(TOKEN),
        "expected_model": MODEL,
        "expected_dimension": 1024,
        "expected_revision": None,
        "max_query_chars": 2000,
        "timeout_seconds": 10,
    }
    return QueryEmbeddingClient(**(values | overrides))  # type: ignore[arg-type]


async def test_the_api_client_embeds_through_the_service(
    service: tuple[int, subprocess.Popen[bytes], Path],
) -> None:
    port, process, log = service
    api = client(port)
    try:
        assert await api.ready() is True
        first = await api.embed("How do I book a coaching session?")
        again = await api.embed("  How do I book a coaching   session?\n")
        other = await api.embed(SECRET_QUERY)
        with pytest.raises(InvalidInputError):
            await api.embed("   ")
        with pytest.raises(QueryEmbeddingError):  # the service serves another model: refused
            await client(port, expected_model="BAAI/bge-m3").embed("hello")
        with pytest.raises(QueryEmbeddingError):  # wrong dimension expected: refused
            await client(port, expected_dimension=768).embed("hello")
        with pytest.raises(QueryEmbeddingError):  # wrong token: refused by the service
            await client(port, token=SecretStr("wrong-token-0123456789-0123456789-xx")).embed("hello")
    finally:
        await api.close()
    assert len(first.vector) == 1024 and first.dimension == 1024 and first.model == MODEL
    assert math.isclose(math.fsum(v * v for v in first.vector), 1.0, abs_tol=1e-9)
    assert first.vector == again.vector  # normalised to the same text
    assert first.vector != other.vector

    started = time.monotonic()
    assert stop_gracefully(process) in SIGNAL_EXIT
    assert time.monotonic() - started < 15
    output = log.read_text(encoding="utf-8", errors="replace")
    order = [
        "query_embedding.ready",
        "Shutting down",
        "query_embedding.stopped",
        "Application shutdown complete",
    ]
    positions = [output.find(marker) for marker in order]
    assert -1 not in positions and positions == sorted(positions), positions
    assert "query_embedding.auth_failed reason=invalid" in output
    for secret in (TOKEN, SECRET_QUERY, "jane doe", "wrong-token-0123456789"):
        assert secret not in output


def _local_addresses() -> list[str]:
    addresses: set[str] = set()
    try:
        addresses.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # no packet is sent for a UDP connect
            addresses.add(probe.getsockname()[0])
    except OSError:
        pass
    return sorted(a for a in addresses if not a.startswith("127.") and a != "0.0.0.0")  # noqa: S104


def test_the_service_is_not_reachable_on_other_interfaces(
    service: tuple[int, subprocess.Popen[bytes], Path],
) -> None:
    port, _, _ = service
    addresses = _local_addresses()
    if not addresses:
        pytest.skip("this machine has no non-loopback IPv4 address")
    for address in addresses:
        with socket.socket() as sock:
            sock.settimeout(2)
            assert sock.connect_ex((address, port)) != 0, f"reachable on {address}"
    with socket.socket() as sock:  # but it is listening on loopback
        sock.settimeout(2)
        assert sock.connect_ex(("127.0.0.1", port)) == 0


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"QUERY_EMBEDDING_SERVICE_TOKEN": ""}, "QUERY_EMBEDDING_SERVICE_TOKEN is not set"),
        ({"QUERY_EMBEDDING_HOST": "0.0.0.0"}, "QUERY_EMBEDDING_HOST"),  # noqa: S104 - must be refused
        (
            {"EMBEDDING_PROVIDER": "huggingface_local", "EMBEDDING_MODEL": "BAAI/bge-m3"},
            "EMBEDDING_MODEL_REVISION",
        ),
    ],
)
def test_the_service_refuses_to_start_unsafely(
    tmp_path: Path, overrides: dict[str, str], needle: str
) -> None:
    port = free_port()
    log = tmp_path / "refused.log"
    process = start(service_env(port, **overrides), log)
    try:
        code = process.wait(60)
    finally:
        if process.poll() is None:
            process.kill()
    output = log.read_text(encoding="utf-8", errors="replace")
    assert code != 0
    assert needle in output
    assert TOKEN not in output
    with socket.socket() as sock:
        sock.settimeout(1)
        assert sock.connect_ex(("127.0.0.1", port)) != 0  # never listened


def test_the_api_process_never_imports_torch(tmp_path: Path) -> None:
    script = textwrap.dedent(
        """
        import sys
        from fastapi.testclient import TestClient
        from app.main import create_app
        import app.integrations.query_embedding  # the client
        with TestClient(create_app()) as client:
            assert client.get("/api/v1/health").status_code == 200
        roots = {"torch", "sentence_transformers", "transformers"}
        heavy = sorted(m for m in sys.modules if m.split(".")[0] in roots)
        print("HEAVY=" + ",".join(heavy))
        """
    )
    env = dict(os.environ)
    env.update(  # configured for the real local model, as in development
        {
            "EMBEDDING_PROVIDER": "huggingface_local",
            "EMBEDDING_MODEL": "BAAI/bge-m3",
            "EMBEDDING_DIMENSIONS": "1024",
            "EMBEDDING_MODEL_REVISION": "5617a9f61b028005a4858fdac845db406aefb181",
            "QUERY_EMBEDDING_SERVICE_TOKEN": TOKEN,
        }
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "HEAVY=\n" in result.stdout or result.stdout.strip().endswith("HEAVY=")
