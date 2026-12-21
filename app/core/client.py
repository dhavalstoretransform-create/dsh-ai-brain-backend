"""Who is calling: client IP and user agent, captured once per request.

Behind a reverse proxy, run uvicorn with ``--proxy-headers --forwarded-allow-ips=<proxy ip>``
so ``request.client.host`` is the real client address. The app never trusts
``X-Forwarded-For`` on its own: anyone could forge it to dodge IP rate limits.
"""

from dataclasses import dataclass

from fastapi import Request

_MAX_USER_AGENT = 255


@dataclass(frozen=True, slots=True)
class ClientInfo:
    ip_address: str
    user_agent: str | None

    @classmethod
    def from_request(cls, request: Request) -> "ClientInfo":
        host = request.client.host if request.client else "unknown"
        agent = request.headers.get("user-agent")
        return cls(ip_address=host[:45], user_agent=agent[:_MAX_USER_AGENT] if agent else None)
