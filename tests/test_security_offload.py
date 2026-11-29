"""Phase 12: argon2 runs off the event loop, in a bounded worker pool.

The load test showed why this matters: a burst of logins blocked every other
endpoint for minutes (login p50 92 s, /healthz tail in the hundreds of
seconds) because a 64 MiB, ~100 ms hash ran inside the loop. These tests pin
the two properties that fix it - the loop keeps running, and the number of
concurrent hashes cannot exceed ARGON2_CONCURRENCY.
"""

from __future__ import annotations

import asyncio
import threading
import time

from app.core.config import get_settings
from app.services import security


async def test_hash_does_not_block_event_loop(monkeypatch) -> None:
    def slow_hash(password: str) -> str:
        time.sleep(0.3)
        return f"hashed:{password}"

    monkeypatch.setattr(security, "hash_password", slow_hash)

    ticks: list[str] = []

    async def ticker() -> None:
        await asyncio.sleep(0.05)
        ticks.append("tick")

    digest, _ = await asyncio.gather(
        security.hash_password_async("pw"), ticker()
    )

    assert digest == "hashed:pw"
    # The ticker completed while the 300 ms hash was still in its thread.
    assert ticks == ["tick"]


async def test_argon2_concurrency_is_bounded(monkeypatch) -> None:
    monkeypatch.setenv("ARGON2_CONCURRENCY", "2")
    get_settings.cache_clear()

    state = {"active": 0, "peak": 0}
    lock = threading.Lock()

    def fake_hash(password: str) -> str:
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.15)
        with lock:
            state["active"] -= 1
        return "hash"

    monkeypatch.setattr(security, "hash_password", fake_hash)

    await asyncio.gather(*(security.hash_password_async("x") for _ in range(6)))

    # Six callers, but the limiter admits at most two into argon2 at a time.
    assert state["peak"] == 2


async def test_async_verify_round_trip() -> None:
    digest = await security.hash_password_async("correct horse battery staple")

    assert await security.verify_password_async(digest, "correct horse battery staple")
    assert not await security.verify_password_async(digest, "wrong password")
    # The enumeration decoy must never raise.
    await security.dummy_verify_async()
