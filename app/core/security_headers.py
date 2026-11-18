"""Hardening headers for the anonymous public-link surface (Phase 8).

The share token lives in the URL PATH, so every response under ``/s/`` must:

- never leak the URL to a third-party origin (``Referrer-Policy: no-referrer``);
- never be cached (``Cache-Control: no-store``) — revocation must not be
  outrun by a shared cache;
- never be MIME-sniffed (``X-Content-Type-Options: nosniff``).

Implemented as pure-ASGI middleware rather than per-route ``response.headers``
writes because the responses that matter most for these headers are the ones
the route body never produces: 404/403/422 from the exception handlers and 429
from the rate limiter. A header set inside a handler silently skips exactly the
responses an attacker probes. A 404 is also heuristically cacheable by RFC 9111
(500 is not), which is why ``no-store`` on the 404 family in particular is a
security control, not decoration.

Scope is the ``/s`` prefix only: every other route keeps its own caching story.
Phase 8.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PUBLIC_LINK_HEADERS: dict[str, str] = {
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


def is_public_link_path(path: str) -> bool:
    """True for ``/s`` and everything under ``/s/`` (route prefix)."""
    return path == "/s" or path.startswith("/s/")


class PublicLinkHeadersMiddleware:
    """Append ``PUBLIC_LINK_HEADERS`` to every HTTP response under ``/s``."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_public_link_path(
            scope.get("path", "")
        ):
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in PUBLIC_LINK_HEADERS.items():
                    headers[name] = value
            await send(message)

        await self._app(scope, receive, send_with_headers)
