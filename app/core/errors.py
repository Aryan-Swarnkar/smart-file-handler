"""Domain exceptions and their HTTP projections.

Every error leaves the API as one JSON envelope so clients (and our own tests)
can match on `error.code` instead of parsing strings:
    {"error": {"code": "...", "message": "...", "details": ...},
     "request_id": "..."}
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse

from app.core.config import get_settings
from app.core.logging import get_logger, request_id_var
from app.core.metrics import DB_POOL_TIMEOUTS

logger = get_logger(__name__)


class AppError(Exception):
    """Base for every *expected* failure raised by services."""

    status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR
    code: str = "internal_error"
    message: str = "Internal server error."

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.message = message or self.message
        self.code = code or self.code
        self.status_code = status_code or self.status_code
        self.details = details
        # e.g. RateLimitedError adds {"Retry-After": "..."}.
        self.headers = headers
        super().__init__(self.message)


class NotFoundError(AppError):
    status_code = status.HTTP_404_NOT_FOUND
    code = "not_found"
    message = "Resource not found."


class ConflictError(AppError):
    status_code = status.HTTP_409_CONFLICT
    code = "conflict"
    message = "Resource conflict."


class DomainValidationError(AppError):
    """Business-rule violation (distinct from request-schema validation)."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "validation_error"
    message = "Validation failed."


class UnauthorizedError(AppError):
    status_code = status.HTTP_401_UNAUTHORIZED
    code = "unauthorized"
    message = "Authentication required."


class ForbiddenError(AppError):
    status_code = status.HTTP_403_FORBIDDEN
    code = "forbidden"
    message = "Not allowed."


class RateLimitedError(AppError):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    code = "rate_limited"
    message = "Too many requests. Try again later."


class PayloadTooLargeError(AppError):
    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    code = "payload_too_large"
    message = "Request body is too large."


_HTTP_ERROR_CODES: dict[int, str] = {
    status.HTTP_400_BAD_REQUEST: "bad_request",
    status.HTTP_401_UNAUTHORIZED: "unauthorized",
    status.HTTP_403_FORBIDDEN: "forbidden",
    status.HTTP_404_NOT_FOUND: "not_found",
    status.HTTP_405_METHOD_NOT_ALLOWED: "method_not_allowed",
    status.HTTP_413_CONTENT_TOO_LARGE: "payload_too_large",
    status.HTTP_422_UNPROCESSABLE_CONTENT: "validation_error",
    status.HTTP_429_TOO_MANY_REQUESTS: "rate_limited",
}


def error_envelope(
    code: str, message: str, details: Any = None
) -> dict[str, Any]:
    """One JSON envelope for every error exit (handlers AND middlewares)."""
    payload: dict[str, Any] = {
        "error": {"code": code, "message": message},
        "request_id": request_id_var.get(),
    }
    if details is not None:
        payload["error"]["details"] = details
    return payload


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(exc.code, exc.message, exc.details),
            headers=exc.headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        # Map framework-raised HTTPException into the same envelope. The code
        # is derived from the status so a 404/405/413 means the same thing
        # whichever layer raised it (Phase 11: one error shape everywhere).
        code = _HTTP_ERROR_CODES.get(exc.status_code, "http_error")
        message = (
            exc.detail if isinstance(exc.detail, str) else "Request failed."
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(code, message),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=error_envelope(
                "validation_error",
                "Invalid request payload.",
                details=jsonable_encoder(exc.errors()),
            ),
        )

    @app.exception_handler(PoolTimeoutError)
    async def handle_pool_timeout(_: Request, exc: PoolTimeoutError) -> JSONResponse:
        """SQL pool exhausted -> 503, not 500.

        A pool timeout is the DB equivalent of admission control: the request
        never reached PostgreSQL. Answering 500 would call it a bug and invite
        an immediate retry storm; 503 + Retry-After is the truth - try again.
        """
        DB_POOL_TIMEOUTS.inc()
        retry_after = get_settings().ADMISSION_RETRY_AFTER_SECONDS
        logger.warning("db_pool_timeout", error=str(exc)[:200])
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=error_envelope(
                "server_busy",
                "The server is busy. Please retry shortly.",
                {"retry_after_seconds": retry_after},
            ),
            headers={"Retry-After": str(retry_after)},
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(_: Request, exc: Exception) -> JSONResponse:
        # Full traceback in logs; never leak internals to the client.
        logger.exception("unhandled_exception", error=str(exc))
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=error_envelope("internal_error", "Internal server error."),
        )
