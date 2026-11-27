"""Hardening headers for the whole API and the anonymous public-link surface.

Phase 8 scoped the first version of this module to ``/s/`` only. Phase 11 adds
``SecurityHeadersMiddleware`` for EVERY response. Both are pure-ASGI
middlewares rather than per-route ``response.headers`` writes because the
responses that matter most are the ones the route body never produces:
404/403/413/422 from the exception handlers and 429 from the rate limiter. A
header set inside a handler silently skips exactly the responses an attacker
probes. A 404 is also heuristically cacheable by RFC 9111 (500 is not), which
is why ``no-store`` on the 404 family in particular is a security control, not
decoration.

The share token lives in the URL PATH, so every response under ``/s/`` must:

- never leak the URL to a third-party origin (``Referrer-Policy: no-referrer``);
- never be cached (``Cache-Control: no-store``) — revocation must not be
  outrun by a shared cache;
- never be MIME-sniffed (``X-Content-Type-Options: nosniff``).
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PUBLIC_LINK_HEADERS: dict[str, str] = {
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}

# Phase 11: every API response (not just /s/) gets these. They are the cheap
# browser-side half of the threat model in docs/SECURITY.md:
# - nosniff: a JSON error must never be rendered as HTML/JS by a browser.
# - DENY: no framing (clickjacking) — the API has no embeddable UI.
# - strict-origin-when-cross-origin: presigned URLs and share tokens stay out
#   of third-party Referer headers; same-origin requests keep full referrers.
# - Permissions-Policy: the API never asks for device capabilities.
# - COOP/CORP: a compromised third-party page cannot open a handle on, or read
#   responses from, this origin.
# - no-store: every response here is per-user (or per-token) data — presigned
#   URLs, metadata, tokens. A shared cache must never keep a copy.
# - CSP default-src 'none': this origin serves JSON, never documents, so the
#   strictest possible policy is also the correct one.
GLOBAL_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Permitted-Cross-Domain-Policies": "none",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    ),
}

# Development-only documentation pages load Swagger/ReDoc assets from a CDN, so
# a `default-src 'none'` policy would break them. They do not exist in
# production (docs_url/redoc_url/openapi_url are None there), so the relaxation
# can never apply to a public deployment.
_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


def _is_docs_path(path: str) -> bool:
    return path == "/openapi.json" or any(
        path == prefix or path.startswith(prefix + "/") for prefix in _DOCS_PATHS
    )


# Only meaningful over TLS (the deployment terminates TLS at Caddy/Funnel), so
# sending it in development would poison localhost for the browser's HSTS
# store. One year + subdomains is the conventional minimum.
HSTS_HEADER = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains"
}


class SecurityHeadersMiddleware:
    """Append ``GLOBAL_SECURITY_HEADERS`` to every HTTP response.

    Pure-ASGI for the same reason as ``PublicLinkHeadersMiddleware``: the
    responses an attacker probes are the error paths (401/404/413/429), which
    a route-level header never reaches. Must be ADDED BEFORE the public-link
    middleware in ``create_app`` — it then runs INSIDE it, so the /s/ scope
    overwrites Referrer-Policy/Cache-Control with its stricter values on the
    way out.
    """

    def __init__(self, app: ASGIApp, *, hsts: bool) -> None:
        self._app = app
        self._headers = dict(GLOBAL_SECURITY_HEADERS)
        if hsts:
            self._headers.update(HSTS_HEADER)
        # Dev-only docs pages need their CDN assets; drop only the CSP there.
        self._docs_headers = {
            name: value
            for name, value in self._headers.items()
            if name != "Content-Security-Policy"
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers_for_request = self._docs_headers if _is_docs_path(
            scope.get("path", "")
        ) else self._headers

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in headers_for_request.items():
                    headers[name] = value
            await send(message)

        await self._app(scope, receive, send_with_headers)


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
