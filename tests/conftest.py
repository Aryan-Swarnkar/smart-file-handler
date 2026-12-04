"""Shared pytest fixtures.

CRITICAL ORDER: environment defaults are set BEFORE `app.main` is imported,
because `create_app()` runs at module import (module-level `app`) and reads
Settings at call time.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

os.environ.setdefault("ENV", "test")
os.environ.setdefault(
    "SECRET_KEY", "unit-test-only-secret-key-0123456789abcdef0123456789abcdef"
)
# 127.0.0.1, not "localhost": on this host `localhost` resolves to ::1 first
# and Docker publishes only on 127.0.0.1, so every NEW connection paid a ~2 s
# IPv6 fallback. With a fresh pool per test that alone added ~50 minutes to a
# full run. The literal keeps the connect single-shot on every platform.
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/smart_file_handler",
)
# Auth tests need a REAL redis (rate limiting) — compose redis on 6379.
# A unique namespace per run keeps rate-limit counters from leaking between
# pytest runs (Redis data outlives the test process).
# db 15 (not the dev stack's db 0): test keys stay isolated from dev traffic.
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/15")
# Storage client endpoint (internal). The PUBLIC endpoint is pinned explicitly
# too: without it, presigned URLs fall back to S3_ENDPOINT_URL and any test that
# asserts on the signed host would silently depend on a developer's .env.
os.environ.setdefault("S3_ENDPOINT_URL", "http://127.0.0.1:9000")
os.environ.setdefault("S3_PUBLIC_ENDPOINT_URL", "http://127.0.0.1:9000")
os.environ.setdefault(
    "RATELIMIT_NAMESPACE", f"rl-test-{os.urandom(4).hex()}"
)
os.environ.setdefault("LOG_FORMAT", "json")

from collections.abc import AsyncGenerator, Generator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.main import create_app
from app.workers.pause import PIPELINE_PAUSE_LOCK_KEY

# How long a test may wait for the pipeline-pause lock before the suite aborts
# with a diagnostic instead of hanging (see _pause_dev_pipeline).
_PAUSE_LOCK_WAIT_SECONDS = 30


@pytest.fixture(autouse=True)
def _reset_settings_cache() -> Generator[None, None, None]:
    """Tests that monkeypatch env vars need a fresh Settings instance."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
async def _flush_rate_limits() -> AsyncGenerator[None, None]:
    """Clear this run's auth rate-limit keys before each test.

    All API tests share client IP 127.0.0.1 — without this, an early test
    hammering login/registration would 429 the rest of the suite. Kept here
    (not in test modules) so every API module inherits it; P3's files suite
    does ~18 registrations per run and needs a clean counter per test.
    """
    namespace = get_settings().RATELIMIT_NAMESPACE
    redis = Redis.from_url(get_settings().REDIS_URL, decode_responses=True)
    try:
        async for key in redis.scan_iter(f"{namespace}:auth:*"):
            await redis.delete(key)
        yield
    finally:
        await redis.aclose()


@pytest.fixture(autouse=True)
async def _hang_watchdog(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> AsyncGenerator[None, None]:
    """Name the culprit when a test wedges instead of letting it run for hours.

    Off by default; set PYTEST_DUMP_AFTER=<seconds> to arm it. When a test is
    still awaiting after that long, every asyncio task's stack is dumped to
    PYTEST_DUMP_FILE (default: <tmp>/pytest_task_dump.txt). py-spy cannot see
    suspended coroutines - this can.

    Why it exists: a clean run once sat at a single test for 25 hours with an
    idle event loop, and neither pg_stat_activity nor py-spy could say which
    await was stuck. 60 seconds of setup here beats a lost day.
    """
    raw = os.environ.get("PYTEST_DUMP_AFTER", "")
    after = float(raw) if raw else 0.0
    if after <= 0:
        yield
        return

    loop = asyncio.get_running_loop()
    dump_path = Path(
        os.environ.get(
            "PYTEST_DUMP_FILE",
            str(tmp_path_factory.getbasetemp() / "pytest_task_dump.txt"),
        )
    )

    def dump() -> None:
        with dump_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n===== still running after {after}s: {request.node.nodeid}\n")
            for task in asyncio.all_tasks(loop):
                fh.write(f"--- task {task.get_name()} coro={task.get_coro()}\n")
                task.print_stack(limit=40, file=fh)

    handle = loop.call_later(after, dump)
    try:
        yield
    finally:
        handle.cancel()


@pytest.fixture(autouse=True)
async def _pause_dev_pipeline() -> AsyncGenerator[None, None]:
    """Hold the pipeline-pause advisory lock for the duration of each test.

    pytest runs against the LIVE dev stack (relay + worker containers poll
    this same database). Without the pause, the relay claims and stamps this
    suite's outbox rows mid-assertion and the worker flips test files to
    `done` behind the API's back - every status assertion after a complete
    becomes a race. Holding the lock makes the suite deterministic; the
    relay drains everything the moment the test releases it (app/workers/
    pause.py - the same lock is a legitimate operator maintenance knob).

    Acquisition is BOUNDED. `pg_advisory_lock` waits forever, and a second
    pytest process (or an abandoned one) holding the key used to hang the
    whole suite silently - once for 23 hours. `pg_try_advisory_lock` in a
    deadline loop turns that into a loud, diagnosable failure in seconds.
    """
    engine = create_async_engine(get_settings().DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        deadline = time.monotonic() + _PAUSE_LOCK_WAIT_SECONDS
        while True:
            acquired = (
                await session.execute(
                    text("SELECT pg_try_advisory_lock(:key)"),
                    {"key": PIPELINE_PAUSE_LOCK_KEY},
                )
            ).scalar_one()
            if acquired:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "pipeline-pause advisory lock still held after "
                    f"{_PAUSE_LOCK_WAIT_SECONDS}s. Another pytest run is alive, "
                    "or a stale one (check: Get-CimInstance Win32_Process | "
                    "Where-Object CommandLine -match pytest). Never run two "
                    "suites at once."
                )
            await asyncio.sleep(0.25)
        try:
            yield
        finally:
            released = (
                await session.execute(
                    text("SELECT pg_advisory_unlock(:key)"),
                    {"key": PIPELINE_PAUSE_LOCK_KEY},
                )
            ).scalar_one()
            assert released is True, "pause lock must have been held by this test"
    await engine.dispose()


@pytest.fixture
async def app_and_client() -> AsyncGenerator[tuple[FastAPI, AsyncClient], None]:
    """The app object alongside a client — needed by tests that mutate
    `app.state` (e.g. the Phase 8.5 Redis-down fail-open check)."""
    app = create_app()
    # httpx ASGITransport does NOT run lifespan; do it explicitly so
    # startup/shutdown (e.g. app.state.redis) is exercised like in prod.
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            yield app, ac


@pytest.fixture
async def client(
    app_and_client: tuple[FastAPI, AsyncClient],
) -> AsyncGenerator[AsyncClient, None]:
    yield app_and_client[1]
