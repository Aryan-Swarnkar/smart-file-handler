"""Phase 11 hardening + observability tests.

Covers the controls the phase adds: body limits, one error envelope for
framework-raised errors, global vs /s/ header precedence, the coarse per-IP
auth bucket, Prometheus instruments, trace context through the outbox, and the
"logs never contain secrets" guarantee.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from app.core.config import get_settings
from app.core.metrics import route_label
from app.core.tracing import outbox_traceparent
from app.db.session import engine
from app.main import create_app
from app.repositories.outbox import OutboxClaim, OutboxRepository
from app.workers.relay import _trace_headers


@asynccontextmanager
async def _app_with_redis() -> AsyncIterator[AsyncClient]:
    """App + Redis WITHOUT lifespan (no S3/engine startup needed).

    Lifespan would create the storage client and hit SeaweedFS; these tests
    only need middleware, the error handlers and app.state.redis.
    """
    app = create_app()
    app.state.redis = Redis.from_url(
        get_settings().REDIS_URL, decode_responses=True
    )
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            yield ac
    finally:
        await app.state.redis.aclose()
        # No lifespan means no shutdown hook: close the global engine's
        # pooled connections, which belong to THIS test's event loop. Without
        # this, the next test's loop inherits dead sockets.
        await engine.dispose()


# --- security headers -------------------------------------------------------


async def test_global_security_headers_on_success_and_error(
    client: AsyncClient,
) -> None:
    ok = await client.get("/healthz")
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert ok.headers["x-frame-options"] == "DENY"
    assert ok.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "camera=()" in ok.headers["permissions-policy"]

    # The responses an attacker probes are the error paths: 401 must carry the
    # same headers (a route-level header write would miss it).
    unauthorized = await client.get("/auth/me")
    assert unauthorized.status_code == 401
    assert unauthorized.headers["x-content-type-options"] == "nosniff"
    assert unauthorized.headers["x-frame-options"] == "DENY"


async def test_public_link_headers_win_inside_s_scope(client: AsyncClient) -> None:
    response = await client.get("/s/not-a-real-token")
    assert response.status_code == 404
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-frame-options"] == "DENY"  # global header kept


async def test_hsts_is_production_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """HSTS is a TLS-only header.

    Development must never send it: an HSTS response on `localhost` is stored
    by the browser and would force the next visit to https://localhost, which
    has no listener (the dev stack is plain HTTP). Production terminates TLS
    at the reverse proxy and must send it.
    """
    dev_app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=dev_app), base_url="http://testserver"
    ) as ac:
        dev = await ac.get("/healthz")
    assert "strict-transport-security" not in dev.headers

    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "p" * 48)
    monkeypatch.setenv("OPS_TOKEN", "h" * 48)
    get_settings.cache_clear()
    prod_app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=prod_app), base_url="http://testserver"
    ) as ac:
        prod = await ac.get("/healthz")
    assert (
        prod.headers["strict-transport-security"]
        == "max-age=31536000; includeSubDomains"
    )


# --- error envelope consistency ---------------------------------------------


async def test_framework_errors_use_the_same_envelope(client: AsyncClient) -> None:
    not_found = await client.get("/definitely-not-a-route")
    assert not_found.status_code == 404
    body = not_found.json()
    assert body["error"]["code"] == "not_found"
    assert set(body) == {"error", "request_id"}
    assert body["request_id"] == not_found.headers["x-request-id"]

    method_not_allowed = await client.put("/healthz")
    assert method_not_allowed.status_code == 405
    assert method_not_allowed.json()["error"]["code"] == "method_not_allowed"


# --- request body limit ------------------------------------------------------


async def test_declared_oversized_body_is_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "64")
    get_settings.cache_clear()
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.post(
            "/auth/login", json={"email": "a@example.com", "password": "x" * 200}
        )
    assert response.status_code == 413
    body = response.json()
    assert body["error"]["code"] == "payload_too_large"
    assert body["error"]["details"]["max_bytes"] == 64
    # The fast path answers before the route runs; the outer RequestId
    # middleware must still correlate the response and the log line.
    assert response.headers["x-request-id"]
    assert body["request_id"] == response.headers["x-request-id"]


async def test_chunked_oversized_body_is_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No Content-Length: the fast path cannot fire, so the counting receive
    must reject it. FastAPI rewrites a non-HTTPException raised during body
    parsing into a generic 400, hence the Starlette HTTPException in the
    middleware (regression: the live drill caught a 400 here)."""
    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "1024")
    get_settings.cache_clear()
    app = create_app()

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(10):
            yield b"x" * 512  # 5 KiB, chunked (no Content-Length)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        response = await ac.post(
            "/auth/login",
            content=chunks(),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413
    body = response.json()
    assert body["error"]["code"] == "payload_too_large"
    assert response.headers["x-request-id"]
    assert body["request_id"] == response.headers["x-request-id"]


async def test_body_limit_does_not_break_normal_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "1048576")
    get_settings.cache_clear()
    async with _app_with_redis() as ac:
        response = await ac.post(
            "/auth/login", json={"email": "a@example.com", "password": "x" * 12}
        )
    # Not 413: the request reached the auth handler (401 = unknown account).
    assert response.status_code == 401


# --- coarse per-IP auth bucket ----------------------------------------------


async def test_auth_ip_bucket_blocks_a_spray_of_distinct_emails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three distinct emails from one IP: the 120/min default would allow all
    three, so the limit is lowered to prove the extra IP bucket is spent."""
    monkeypatch.setenv("AUTH_IP_RATELIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()
    async with _app_with_redis() as ac:
        first = await ac.post(
            "/auth/login", json={"email": "spray1@example.com", "password": "x" * 12}
        )
        second = await ac.post(
            "/auth/login", json={"email": "spray2@example.com", "password": "x" * 12}
        )
        third = await ac.post(
            "/auth/login", json={"email": "spray3@example.com", "password": "x" * 12}
        )
    assert first.status_code == 401
    assert second.status_code == 401
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limited"
    assert "Retry-After" in third.headers


# --- metrics ----------------------------------------------------------------


async def test_metrics_are_exposed_after_traffic(client: AsyncClient) -> None:
    await client.get("/healthz")
    await client.get("/auth/me")  # a 401 that must still be measured

    response = await client.get("/metrics")
    assert response.status_code == 200
    text = response.text
    assert "sfh_http_requests_total" in text
    assert "sfh_http_request_duration_seconds_bucket" in text
    assert "sfh_http_requests_in_flight" in text
    assert "sfh_db_pool_connections" in text
    # The scrape itself must not be counted (endpoint label is `metrics`).
    assert 'route="metrics"' not in text


def test_route_labels_are_bounded() -> None:
    # Matched routes use the endpoint function name, never the raw path.
    assert route_label({"path": "/healthz", "type": "http"}) == "unmatched"
    # Unrouted paths (404, probes) collapse into ONE series; the path is
    # attacker-controlled and must never become a label.
    assert route_label({"path": "/scan/one", "type": "http"}) == "unmatched"
    assert route_label({"path": "/scan/two", "type": "http"}) == "unmatched"

    def endpoint() -> None: ...

    assert route_label({"path": "/x", "endpoint": endpoint}) == "endpoint"


# --- trace context through the outbox ---------------------------------------


def test_no_traceparent_when_tracing_is_disabled() -> None:
    assert outbox_traceparent() is None


async def test_outbox_payload_carries_traceparent_inside_a_span() -> None:
    from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, use_span
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    # Local NullPool engine: the autouse suite engine is pooled per event loop,
    # and this test must not hand a dead socket to the next test's loop.
    local_engine = create_async_engine(
        get_settings().DATABASE_URL, poolclass=NullPool
    )
    factory = async_sessionmaker(local_engine, expire_on_commit=False)
    ctx = SpanContext(
        trace_id=0x1234567890ABCDEF1234567890ABCDEF,
        span_id=0x1234567890ABCDEF,
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    fixed = NonRecordingSpan(ctx)
    try:
        with use_span(fixed, end_on_exit=False):
            async with factory() as session:
                row = await OutboxRepository(session).insert_event(
                    event_type="file.uploaded", payload={"file_id": "abc"}
                )
                payload = dict(row.payload)
                await session.rollback()
    finally:
        await local_engine.dispose()
    assert payload["traceparent"] == (
        "00-1234567890abcdef1234567890abcdef-1234567890abcdef-01"
    )
    # Existing payload keys are untouched.
    assert payload["file_id"] == "abc"


def test_relay_forwards_traceparent_only_when_present() -> None:
    with_trace = OutboxClaim(
        id=1,
        event_type="file.uploaded",
        payload={"file_id": "abc", "traceparent": "00-aa-bb-01"},
        attempts=1,
    )
    assert _trace_headers(with_trace) == {"traceparent": "00-aa-bb-01"}
    without = OutboxClaim(
        id=2, event_type="file.uploaded", payload={"file_id": "abc"}, attempts=1
    )
    assert _trace_headers(without) == {}


# --- log hygiene ------------------------------------------------------------

_SECRET_FIELD = re.compile(
    r"\b(password|access_token|refresh_token|share_token|presigned_url)\s*="
)
_LOGGER_CALL = re.compile(
    r"logger\.(?:debug|info|warning|error|exception|critical)\("
    r"(?:[^()]|\([^()]*\))*\)",
    re.DOTALL,
)


def test_no_logger_call_logs_a_secret_field() -> None:
    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders: list[str] = []
    for path in app_dir.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for match in _LOGGER_CALL.finditer(source):
            if _SECRET_FIELD.search(match.group()):
                offenders.append(f"{path.name}: {match.group()[:80]}")
    assert offenders == [], f"logger calls with secret fields: {offenders}"


async def test_captured_auth_logs_contain_no_credentials(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Assert on the FORMATTED output, not on structlog's event dicts.

    `structlog.testing.capture_logs()` swaps the processor list, but configured
    loggers are cached on first use (`cache_logger_on_first_use=True`), so a
    logger first bound by an earlier test keeps rendering through the old list
    and the capture silently comes back empty. pytest's caplog sees what is
    actually emitted through the stdlib handler — the thing an operator reads.
    """
    caplog.set_level(logging.INFO)
    password = "CorrectHorseBatteryStaple-9"
    email = f"logscan-{os.urandom(4).hex()}@example.com"

    registered = await client.post(
        "/auth/register", json={"email": email, "password": password}
    )
    assert registered.status_code == 201
    login = await client.post(
        "/auth/login", json={"email": email, "password": password}
    )
    assert login.status_code == 200

    emitted = caplog.text
    assert "user_registered" in emitted
    assert "user_login" in emitted

    assert password not in emitted
    tokens = login.json()
    assert tokens["access_token"] not in emitted
    assert tokens["refresh_token"] not in emitted
    assert "X-Amz-Signature" not in emitted
    assert "presigned" not in emitted.lower()
