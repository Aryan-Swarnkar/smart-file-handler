"""Guard for the operational endpoints (/metrics, detailed /readyz).

Phase 11 serves Prometheus metrics on the SAME port as the app, and readiness
details name the failing dependency. Both are useful to an operator and to an
attacker mapping the service, so they are Bearer-token protected whenever an
``OPS_TOKEN`` is configured — and REQUIRED in production (config validation
refuses to start without one).

Development stays frictionless: the compose stack binds every published port
to 127.0.0.1, so an open /metrics is not reachable off-host.

Fail-closed: if an app somehow runs with ``ENV=production`` and no token (e.g.
the settings object was constructed around the validator), the endpoint answers
404 rather than publishing telemetry.
"""

from __future__ import annotations

import secrets

from fastapi import Request

from app.core.config import Settings, get_settings
from app.core.errors import NotFoundError, UnauthorizedError


def _presented_token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    value = value.strip()
    return value or None


def require_ops_access(
    request: Request, settings: Settings | None = None
) -> None:
    """Authorize (or reject) an operational request. Raises on failure."""
    settings = settings or get_settings()
    expected = settings.ops_token
    if expected is None:
        if settings.is_production:
            raise NotFoundError()
        return
    presented = _presented_token(request)
    # compare_digest keeps the check constant-time: a byte-by-byte compare
    # would leak the token prefix through timing.
    if presented is None or not secrets.compare_digest(presented, expected):
        raise UnauthorizedError(
            "Invalid ops token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
