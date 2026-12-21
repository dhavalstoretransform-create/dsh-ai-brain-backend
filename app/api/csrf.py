"""CSRF protection for the cookie-authenticated endpoints (login, refresh, logout).

Three layers, any one of which stops a cross-site request:
1. The refresh cookie is ``SameSite=Strict`` (or Lax) and scoped to ``/api/v1/auth``.
2. The ``Origin`` header (or ``Referer`` if Origin is absent) must be in ``CORS_ORIGINS``.
   A request with neither is refused.
3. The ``X-CSRF-Protection: 1`` header is required. Cross-site HTML forms cannot set
   custom headers, and cross-origin ``fetch`` can only do so after a CORS preflight that
   only allowed origins pass.

Endpoints authenticated by a Bearer access token do not need this: browsers never attach
that header automatically.
"""

from urllib.parse import urlsplit

from fastapi import Request

from app.api.deps import SettingsDep
from app.core.exceptions import PermissionDeniedError

CSRF_HEADER = "X-CSRF-Protection"


class CsrfRejectedError(PermissionDeniedError):
    code = "csrf_rejected"
    message = "This request was blocked because it did not come from an allowed origin."


def _request_origin(request: Request) -> str | None:
    if origin := request.headers.get("origin"):
        return None if origin == "null" else origin.rstrip("/")
    if referer := request.headers.get("referer"):
        parts = urlsplit(referer)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
    return None


def verify_csrf(request: Request, settings: SettingsDep) -> None:
    if request.headers.get(CSRF_HEADER) != "1":
        raise CsrfRejectedError()
    origin = _request_origin(request)
    if origin is None or origin not in settings.CORS_ORIGINS:
        raise CsrfRejectedError()
