"""Every API route needs a valid access token, except an explicit list of public ones.

The routes come from the app's own OpenAPI schema, so a new route is swept automatically: one added
without the authentication dependency fails here until it is protected or deliberately listed below.
"""

import re
import uuid

import pytest

from tests.helpers import CSRF_HEADERS, ApiHelper

pytestmark = pytest.mark.postgres

PREFIX = "/api/v1"
# (method, path) that are public on purpose. Refresh and logout use the HttpOnly cookie instead.
PUBLIC = {
    ("GET", f"{PREFIX}/health"),
    ("GET", f"{PREFIX}/health/readiness"),
    ("POST", f"{PREFIX}/auth/login"),
    ("POST", f"{PREFIX}/auth/refresh"),
    ("POST", f"{PREFIX}/auth/logout"),
}
_PARAMETER = re.compile(r"\{([^}]+)\}")


def _operations(api: ApiHelper) -> list[tuple[str, str, dict]]:
    schema = api.app.openapi()
    return [
        (method.upper(), path, operation)
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
    ]


def _concrete(path: str) -> str:
    def value(match: re.Match[str]) -> str:
        name = match.group(1)
        if name == "action":
            return "cancel"
        return str(uuid.uuid4()) if name.endswith("_id") else "some-key"

    return _PARAMETER.sub(value, path)


def test_the_public_routes_are_exactly_the_listed_ones(api: ApiHelper) -> None:
    operations = _operations(api)
    assert len(operations) > len(PUBLIC)  # the sweep sees the routers, not an empty schema
    unprotected = {(m, p) for m, p, op in operations if not op.get("security")}
    assert unprotected == PUBLIC


def test_every_protected_route_refuses_a_missing_or_invalid_token(api: ApiHelper) -> None:
    refused: list[str] = []
    for method, path, _ in _operations(api):
        if (method, path) in PUBLIC:
            continue
        url = _concrete(path)
        for headers in ({}, {"Authorization": "Bearer not-a-valid-token"}):
            response = api.client.request(method, url, headers={**CSRF_HEADERS, **headers})
            code = response.json().get("error", {}).get("code") if response.content else None
            if (response.status_code, code) != (401, "not_authenticated"):
                refused.append(f"{method} {path} {sorted(headers)}: {response.status_code} {code}")
    assert refused == []
