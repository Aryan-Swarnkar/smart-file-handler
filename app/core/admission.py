"""Per-process in-flight request cap (Phase 12 load shedding).

The event loop can queue an unbounded number of coroutines. Under a 1 000-user
burst the API answered some requests after eleven minutes because nothing
bounded that queue: every request was admitted, then waited behind thousands of
others, and the client learned nothing until the timeout. This middleware
admits at most `MAX_IN_FLIGHT_REQUESTS` concurrent requests per process and
answers the rest with a fast 503 + `Retry-After`.

Why shed instead of queue:

- A 503 in 2 ms is a useful signal; a 200 in 11 minutes is not.
- The work is not lost: clients retry, and the per-account limiter still
  protects the backend from a retry storm.
- The cap is per process, so `api` replicas scale the admitted concurrency
  linearly - the same knob works behind a load balancer.

Health and metrics are exempt: shedding them would remove the instance from
rotation exactly when an operator needs to see why it is busy.

Pure ASGI on purpose: no body buffering, and the counter is a plain int
mutated only on the event loop (no lock, no await between check and increment).
"""

from __future__ import annotations

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.errors import error_envelope
from app.core.metrics import REQUESTS_SHED

# Never shed these: liveness, readiness, metrics, and the root index.
_EXEMPT_PATHS = frozenset({"/", "/healthz", "/readyz", "/metrics"})
_BUSY_MESSAGE = "The server is busy. Please retry shortly."


class InFlightLimitMiddleware:
    """Answer 503 once `max_in_flight` requests are already being handled."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_in_flight: int,
        retry_after_seconds: int = 1,
    ) -> None:
        self._app = app
        self._max_in_flight = max_in_flight
        self._retry_after_seconds = retry_after_seconds
        self._in_flight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            self._max_in_flight <= 0
            or scope["type"] != "http"
            or scope["path"] in _EXEMPT_PATHS
        ):
            await self._app(scope, receive, send)
            return

        if self._in_flight >= self._max_in_flight:
            REQUESTS_SHED.inc()
            response = JSONResponse(
                status_code=503,
                content=error_envelope(
                    "server_busy",
                    _BUSY_MESSAGE,
                    {"retry_after_seconds": self._retry_after_seconds},
                ),
                headers={"Retry-After": str(self._retry_after_seconds)},
            )
            await response(scope, receive, send)
            return

        self._in_flight += 1
        try:
            await self._app(scope, receive, send)
        finally:
            self._in_flight -= 1
