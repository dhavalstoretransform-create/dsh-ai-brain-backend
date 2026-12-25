from collections.abc import Iterator

from fastapi.testclient import TestClient


def test_health_returns_expected_payload(client: TestClient) -> None:
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy", "application": "DSH AI Brain", "version": "1.0.0"}
    assert response.headers["X-Request-ID"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_cors_allows_configured_origin(client: TestClient) -> None:
    response = client.options(
        "/api/v1/health",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_cors_rejects_unknown_origin(client: TestClient) -> None:
    response = client.get("/api/v1/health", headers={"Origin": "https://evil.example"})

    assert "access-control-allow-origin" not in response.headers


def test_unknown_route_uses_standard_error_shape(client: TestClient) -> None:
    response = client.get("/api/v1/does-not-exist", headers={"X-Request-ID": "trace-12345678"})

    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "not_found", "message": "Not Found", "request_id": "trace-12345678"}
    }


def test_malformed_request_id_is_replaced(client: TestClient) -> None:
    response = client.get("/api/v1/health", headers={"X-Request-ID": "bad id\nwith newline"})

    assert response.headers["X-Request-ID"] != "bad id\nwith newline"


def test_docs_available_outside_production(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    assert client.get("/api/v1/openapi.json").status_code == 200


def test_oversized_request_bodies_are_refused_with_the_standard_error_shape(client: TestClient) -> None:
    limit = client.app.state.settings.REQUEST_BODY_MAX_BYTES
    origin = "http://localhost:5173"
    response = client.post(
        "/api/v1/auth/login",
        content=b"{" + b" " * limit + b"}",
        headers={"Content-Type": "application/json", "Origin": origin, "X-Request-ID": "trace-limit-0001"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"
    assert response.headers["X-Request-ID"] == "trace-limit-0001"
    assert response.headers["access-control-allow-origin"] == origin

    def chunked() -> Iterator[bytes]:  # no Content-Length: counted as it streams
        yield b"{"
        for _ in range(limit // 4096 + 1):
            yield b" " * 4096
        yield b"}"

    response = client.post(
        "/api/v1/auth/login", content=chunked(), headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413


def test_bodies_within_the_limit_reach_the_route(client: TestClient) -> None:
    response = client.post("/api/v1/auth/login", json={"email": "nobody@example.com", "password": "x"})
    assert response.status_code != 413
