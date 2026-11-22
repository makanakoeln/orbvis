"""The host names the current request reached this site by.

A URL naming one of them points at this site, whatever the machine calls
itself: a reverse proxy, a CNAME or a public DNS name.
"""

from __future__ import annotations

from contextvars import ContextVar
from ipaddress import ip_address

from starlette.types import ASGIApp, Receive, Scope, Send

# A forged header only adds names, which makes a check that uses them stricter.
_HEADERS = (b"host", b"x-forwarded-host", b"x-forwarded-server")

request_hosts: ContextVar[tuple[str, ...]] = ContextVar("request_hosts", default=())


def _is_ip(host: str) -> bool:
    try:
        ip_address(host)
    except ValueError:
        return False
    return True


def _hosts(raw_headers: list[tuple[bytes, bytes]]) -> tuple[str, ...]:
    out: list[str] = []
    for name, value in raw_headers:
        if name not in _HEADERS:
            continue
        for entry in value.decode("latin-1").split(","):
            host = entry.strip()
            if _is_ip(host):
                pass
            elif host.startswith("["):
                host = host[1 : host.find("]")] if "]" in host else host
            elif host.count(":") == 1:
                host = host.split(":", 1)[0]
            if host:
                out.append(host)
    return tuple(out)


class RequestHostsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = request_hosts.set(_hosts(scope.get("headers", [])))
        try:
            await self.app(scope, receive, send)
        finally:
            request_hosts.reset(token)
