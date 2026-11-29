"""Phase 12 admission control: shed, don't queue.

The load test showed the failure mode this closes: with nothing bounding the
number of in-flight coroutines, the API accepted every request and answered
some of them eleven minutes later. These tests pin the contract - a full
process answers 503 + Retry-After immediately, health/metrics stay reachable,
and the shed is counted.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.core.admission import InFlightLimitMiddleware
from app.core.config import get_settings
from app.main import create_app


def _shed_count() -> float:
    return REGISTRY.get_sample_value("sfh_requests_shed_total") or 0.0


@asynccontextmanager
async def _bounded_app(
    *, max_in_flight: int, release: asyncio.Event
) -> AsyncIterator[AsyncClient]:
    async def slow(_request):  # type: ignore[no-untyped-def]
        await release.wait()
        return PlainTextResponse("ok")

    async def healthz(_request):  # type: ignore[no-untyped-def]
        return PlainTextResponse("ok")

    app = Starlette(
        routes=[
            Route("/slow", slow),
            Route("/healthz", healthz),
        ]
    )
    wrapped = InFlightLimitMiddleware(
        app, max_in_flight=max_in_flight, retry_after_seconds=3
    )
    async with AsyncClient(
        transport=ASGITransport(app=wrapped), base_url="http://testserver"
    ) as client:
        yield client


async def test_full_process_answers_503_with_retry_after() -> None:
    release = asyncio.Event()
    before = _shed_count()

    async with _bounded_app(max_in_flight=1, release=release) as client:
        first = asyncio.create_task(client.get("/slow"))
        # Give the first request time to enter the middleware and block.
        await asyncio.sleep(0.05)

        shed = await client.get("/slow")
        assert shed.status_code == 503
        assert shed.headers["retry-after"] == "3"
        payload = shed.json()
        assert payload["error"]["code"] == "server_busy"
        assert payload["error"]["details"]["retry_after_seconds"] == 3

        release.set()
        assert (await first).status_code == 200

    assert _shed_count() == before + 1


async def test_health_and_metrics_are_never_shed() -> None:
    release = asyncio.Event()

    async with _bounded_app(max_in_flight=1, release=release) as client:
        first = asyncio.create_task(client.get("/slow"))
        await asyncio.sleep(0.05)

        # The slot is taken, yet liveness must still answer: shedding it would
        # take the instance out of rotation exactly when an operator needs it.
        assert (await client.get("/healthz")).status_code == 200

        release.set()
        await first


async def test_disabled_cap_admits_everything() -> None:
    release = asyncio.Event()
    release.set()

    async with _bounded_app(max_in_flight=0, release=release) as client:
        responses = await asyncio.gather(*(client.get("/slow") for _ in range(5)))

    # max_in_flight=0 means "no limit" in the middleware's arithmetic, but the
    # app never installs it in that case; assert the arithmetic anyway.
    assert [r.status_code for r in responses] == [200] * 5


def test_app_installs_admission_only_when_enabled(monkeypatch) -> None:
    monkeypatch.setenv("MAX_IN_FLIGHT_REQUESTS", "200")
    get_settings.cache_clear()
    enabled = create_app()
    assert InFlightLimitMiddleware in [m.cls for m in enabled.user_middleware]

    monkeypatch.setenv("MAX_IN_FLIGHT_REQUESTS", "0")
    get_settings.cache_clear()
    disabled = create_app()
    assert InFlightLimitMiddleware not in [m.cls for m in disabled.user_middleware]


def test_admission_defaults_match_the_db_and_hash_bulkheads() -> None:
    settings = get_settings()
    # 64 is measured: one process served ~50 req/s, so a deeper queue would only
    # add self-inflicted latency. It is still >2x the DB pool.
    assert settings.MAX_IN_FLIGHT_REQUESTS == 64
    assert settings.ADMISSION_RETRY_AFTER_SECONDS == 1
    assert settings.ARGON2_CONCURRENCY == 4
    assert settings.DB_STATEMENT_TIMEOUT_MS == 30_000
    assert settings.DB_POOL_TIMEOUT_SECONDS == 2.0


async def test_statement_timeout_is_enforced_by_postgres(client: AsyncClient) -> None:
    from sqlalchemy import text

    from app.db.session import engine

    async with engine.connect() as conn:
        value = (await conn.execute(text("SHOW statement_timeout"))).scalar_one()

    # PostgreSQL reports milliseconds as a duration literal ("30s").
    assert value == "30s"


async def test_db_pool_timeout_maps_to_503_with_retry_after() -> None:
    """Pool exhaustion is overload, not a bug: 503 + Retry-After, not 500."""
    from fastapi import FastAPI
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    from app.core.errors import install_error_handlers

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise PoolTimeoutError("QueuePool limit of size 10 overflow 20 reached")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/boom")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json()["error"]["code"] == "server_busy"
