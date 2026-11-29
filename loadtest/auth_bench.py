"""Focused login benchmark: argon2 cost and event-loop blocking (Phase 12).

`POST /auth/login` verifies an argon2id hash (64 MiB, 3 passes). Before the
Phase 12 optimisation that work ran ON the event loop, so a burst of logins
stalled every other endpoint. This script makes the cost visible:

    N logins at concurrency C, while a probe hits /healthz every 50 ms.

    login p50/p95/p99  -> hashing throughput and queueing
    probe p50/p95/max  -> how long the event loop was unavailable

Run before and after a change to the auth path and keep both tables.

    uv run python loadtest/auth_bench.py --users 200 --concurrency 50

Reads the manifest written by seed.py (LOADTEST_MANIFEST).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

MANIFEST_PATH = Path(
    os.environ.get(
        "LOADTEST_MANIFEST", Path(__file__).resolve().parent / ".seed-s.json"
    )
)


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round((p / 100) * (len(ordered) - 1))))
    return ordered[k]


def _row(label: str, samples: list[float]) -> str:
    if not samples:
        return f"{label:<22} (no samples)"
    return (
        f"{label:<22} n={len(samples):>4} p50={_pct(samples, 50):8.1f}ms "
        f"p95={_pct(samples, 95):8.1f}ms p99={_pct(samples, 99):8.1f}ms "
        f"max={max(samples):8.1f}ms"
    )


async def main(manifest: dict[str, Any], args: argparse.Namespace) -> None:
    users = manifest["users"][: args.users]
    password = manifest["password"]
    sem = asyncio.Semaphore(args.concurrency)
    login_samples: list[float] = []
    failures: list[str] = []
    probe_samples: list[float] = []
    stop = asyncio.Event()

    limits = httpx.Limits(
        max_connections=max(20, args.concurrency * 2),
        max_keepalive_connections=max(20, args.concurrency),
    )
    async with httpx.AsyncClient(
        base_url=args.host, timeout=120, limits=limits
    ) as client:

        async def probe() -> None:
            while not stop.is_set():
                started = time.perf_counter()
                try:
                    resp = await client.get("/healthz")
                    elapsed = (time.perf_counter() - started) * 1000
                    if resp.status_code == 200:
                        probe_samples.append(elapsed)
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(args.probe_interval)

        async def login(entry: dict[str, Any]) -> None:
            async with sem:
                started = time.perf_counter()
                try:
                    resp = await client.post(
                        "/auth/login",
                        json={"email": entry["email"], "password": password},
                    )
                except httpx.HTTPError as exc:
                    failures.append(type(exc).__name__)
                    return
                elapsed = (time.perf_counter() - started) * 1000
                if resp.status_code == 200:
                    login_samples.append(elapsed)
                else:
                    failures.append(f"{resp.status_code} {resp.text[:80]}")

        probe_task = asyncio.create_task(probe())
        started = time.perf_counter()
        await asyncio.gather(*(login(u) for u in users))
        wall = time.perf_counter() - started
        stop.set()
        await probe_task

    print(
        f"host={args.host} users={len(users)} concurrency={args.concurrency} "
        f"wall={wall:.1f}s login_rps={len(login_samples) / wall:.1f}"
    )
    print(_row("POST /auth/login", login_samples))
    print(_row("GET /healthz (probe)", probe_samples))
    print(f"failures={len(failures)}")
    for failure in sorted(set(failures))[:5]:
        print(f"  {failure}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:8010")
    parser.add_argument("--users", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--probe-interval", type=float, default=0.05)
    cli = parser.parse_args()
    asyncio.run(main(json.loads(MANIFEST_PATH.read_text(encoding="utf-8")), cli))
