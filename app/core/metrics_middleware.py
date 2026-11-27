"""HTTP metrics middleware (Phase 11).

Pure ASGI, for the same reason as the other middlewares in this package: it
must measure the error paths (401/404/413/429/500) that never reach a route
handler, and it must not buffer streaming responses.

The route label is resolved AFTER the app returns, because Starlette only puts
`endpoint`/`route` into the scope once a route matched. Failed matches (404)
fall back to the UUID-normalised path, keeping series cardinality bounded.
"""

from __future__ import annotations

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.metrics import (
    HTTP_IN_FLIGHT,
    HTTP_REQUEST_DURATION,
    HTTP_REQUESTS,
    is_metrics_path,
    route_label,
)


class MetricsMiddleware:
    """Count, time and gauge every HTTP request served by this process."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # /metrics is excluded so a scrape never shows up as its own traffic.
        if scope["type"] != "http" or is_metrics_path(scope):
            await self._app(scope, receive, send)
            return

        method = scope.get("method", "UNKNOWN")
        status = "500"
        started = time.perf_counter()
        HTTP_IN_FLIGHT.inc()

        async def send_with_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = str(message["status"])
            await send(message)

        try:
            await self._app(scope, receive, send_with_status)
        finally:
            HTTP_IN_FLIGHT.dec()
            route = route_label(scope)
            HTTP_REQUESTS.labels(method=method, route=route, status=status).inc()
            HTTP_REQUEST_DURATION.labels(method=method, route=route).observe(
                time.perf_counter() - started
            )
