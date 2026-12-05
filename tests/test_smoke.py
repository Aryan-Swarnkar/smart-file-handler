"""P0 smoke tests: app boots, endpoints respond, error envelope is uniform."""

from __future__ import annotations

import asyncio
import time

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from app.core.config import get_settings
from app.main import create_app


async def test_healthz_ok(client: AsyncClient) -> None:
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert "x-request-id" in resp.headers


async def test_root_index(client: AsyncClient) -> None:
    resp = await client.get("/")
    assert resp.status_code == 200
    body = resp.json()
    assert body["service"] == "smart-file-handler"
    assert body["status"] == "ok"


async def test_openapi_available(client: AsyncClient) -> None:
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200
    assert "/healthz" in resp.json()["paths"]


async def test_unknown_route_returns_envelope(client: AsyncClient) -> None:
    resp = await client.get("/definitely/not/here")
    assert resp.status_code == 404
    body = resp.json()
    assert body["error"]["code"] == "not_found"
    assert body["request_id"] == resp.headers["x-request-id"]


async def test_readyz_reports_redis_down() -> None:
    """Dependency-down readiness: a dead Redis client must yield 503 + names.

    conftest now points REDIS_URL at the real compose redis (auth tests need
    it), so this test swaps in a dead client AFTER lifespan startup.
    """
    app = create_app()
    async with app.router.lifespan_context(app):
        app.state.redis = Redis.from_url(
            "redis://127.0.0.1:1/0",  # closed port
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            resp = await ac.get("/readyz")
    assert resp.status_code == 503
    assert resp.json()["checks"]["redis"] == "down"


async def test_readyz_bounds_a_hanging_storage_ping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung dependency must not hang the probe.

    Measured live: with object storage stopped behind Docker's userland proxy
    the TCP connect still succeeds and the request hangs, so /readyz took 23.5 s
    to report `s3: down`. A readiness probe cannot afford that; the budget turns
    it into a prompt 503 that names the dependency.
    """

    class HangingStorage:
        async def ping(self) -> None:
            await asyncio.sleep(30)

    monkeypatch.setenv("READINESS_CHECK_TIMEOUT_SECONDS", "0.2")
    get_settings.cache_clear()
    app = create_app()
    try:
        async with app.router.lifespan_context(app):
            app.state.storage = HangingStorage()
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                started = time.monotonic()
                resp = await ac.get("/readyz")
                elapsed = time.monotonic() - started
    finally:
        get_settings.cache_clear()
    assert resp.status_code == 503
    assert resp.json()["checks"]["s3"] == "down"
    assert elapsed < 3.0


async def test_readyz_accepts_incoming_request_id(client: AsyncClient) -> None:
    resp = await client.get("/healthz", headers={"x-request-id": "test-req-42"})
    assert resp.headers["x-request-id"] == "test-req-42"
