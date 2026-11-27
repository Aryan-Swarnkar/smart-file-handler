"""Request-body size guard (Phase 11).

Uploads do not pass through here: the client PUTs bytes straight to object
storage with a presigned URL, so `MAX_REQUEST_BODY_BYTES` only bounds JSON/API
payloads (1 MiB by default). Two enforcement points, both needed:

1. **Content-Length fast path** — a declared-oversized body is refused before
   a single byte is buffered; the client gets `413 payload_too_large` in the
   standard envelope.
2. **Counting `receive`** — a chunked request (or a lying Content-Length)
   would otherwise stream past the check. The wrapper raises a Starlette
   `HTTPException` as soon as the cumulative body crosses the cap: FastAPI
   deliberately re-raises those (it rewrites any OTHER exception thrown while
   parsing the body into a generic 400), so the app's handler renders the same
   413 envelope.

Pure ASGI on purpose: `BaseHTTPMiddleware` buffers/consumes the body and
would hide the raw `receive` callable this middleware must wrap to count
bytes.
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import PayloadTooLargeError, error_envelope


class RequestSizeLimitMiddleware:
    """Reject HTTP bodies larger than ``max_bytes`` with a 413 envelope."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        declared = Headers(scope=scope).get("content-length")
        if declared is not None:
            try:
                size = int(declared)
            except ValueError:
                size = -1
            if size > self._max_bytes:
                response = JSONResponse(
                    status_code=PayloadTooLargeError.status_code,
                    content=error_envelope(
                        PayloadTooLargeError.code,
                        PayloadTooLargeError.message,
                        {"max_bytes": self._max_bytes},
                    ),
                )
                await response(scope, receive, send)
                return

        received = 0

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max_bytes:
                    # Starlette HTTPException, not the domain error: FastAPI
                    # turns every other exception from the body read into a
                    # generic 400. The registered handler maps 413 back to the
                    # `payload_too_large` envelope.
                    raise StarletteHTTPException(
                        status_code=PayloadTooLargeError.status_code,
                        detail=PayloadTooLargeError.message,
                    )
            return message

        await self._app(scope, counting_receive, send)
