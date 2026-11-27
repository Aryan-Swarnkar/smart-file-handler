"""Access-check latency vs folder depth (Phase 12).

Resolves a viewer's access to a folder that lives 1, 5, 10 or 20 levels below
the shared root. The viewer holds ONE viewer grant on level 1, so every read
at depth D makes the recursive ancestor walk do D levels of work - exactly the
query that decides whether a closure table is needed.

Requests are PACED (`--rps`, default 6). The API applies a global per-account
limit (`USER_RATELIMIT_PER_MINUTE`, 600) on every authenticated call, so a
tight loop would measure the limiter (429) instead of the access check. A 429
is waited out via Retry-After and the sample is discarded, never counted.

`--requests` samples per depth after a `--warmup` set; p50/p95/max are
reported. Concurrency stays 1 so the number is the check's own cost, not
queueing.

    uv run python loadtest/access_depth.py --host http://127.0.0.1:8010

Reads the manifest written by seed.py (LOADTEST_MANIFEST, default
loadtest/.seed-s.json).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

MANIFEST_PATH = Path(
    os.environ.get(
        "LOADTEST_MANIFEST", Path(__file__).resolve().parent / ".seed-s.json"
    )
)


async def _login(client: httpx.AsyncClient, email: str, password: str) -> str:
    resp = await client.post(
        "/auth/login", json={"email": email, "password": password}
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round((p / 100) * (len(ordered) - 1))))
    return ordered[k]


async def _timed(
    client: httpx.AsyncClient, folder_id: str, headers: dict[str, str]
) -> float:
    """One measured GET /folders/{id}; waits out 429s without counting them."""
    while True:
        started = time.perf_counter()
        resp = await client.get(f"/folders/{folder_id}", headers=headers)
        elapsed_ms = (time.perf_counter() - started) * 1000
        if resp.status_code == 429:
            retry_after = float(resp.headers.get("Retry-After", "1"))
            await asyncio.sleep(retry_after + 0.05)
            continue
        if resp.status_code != 200:
            raise SystemExit(f"HTTP {resp.status_code} {resp.text[:200]}")
        return elapsed_ms


async def main(manifest: dict[str, Any], args: argparse.Namespace) -> None:
    bench = manifest["deep"][0]
    password = manifest["password"]
    interval = 1.0 / args.rps

    async with httpx.AsyncClient(base_url=args.host, timeout=30) as client:
        token = await _login(client, bench["viewer_email"], password)
        headers = {"Authorization": f"Bearer {token}"}
        rows: list[tuple[str, float, float, float, float]] = []
        for depth_label, folder_id in bench["depths"].items():
            for _ in range(args.warmup):
                await client.get(f"/folders/{folder_id}", headers=headers)
                await asyncio.sleep(interval)

            samples: list[float] = []
            for _ in range(args.requests):
                samples.append(await _timed(client, folder_id, headers))
                await asyncio.sleep(interval)
            rows.append(
                (
                    depth_label,
                    statistics.median(samples),
                    _pct(samples, 95),
                    max(samples),
                    statistics.mean(samples),
                )
            )

    print(
        f"viewer={bench['viewer_email']} owner={bench['owner_email']} "
        f"n={args.requests} per depth at {args.rps:g} req/s"
    )
    print(f"{'depth':>5} {'p50 ms':>9} {'p95 ms':>9} {'max ms':>9} {'mean ms':>9}")
    for depth, p50, p95, worst, mean in rows:
        print(f"{depth:>5} {p50:>9.2f} {p95:>9.2f} {worst:>9.2f} {mean:>9.2f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:8010")
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--rps", type=float, default=6.0)
    cli = parser.parse_args()
    asyncio.run(main(json.loads(MANIFEST_PATH.read_text(encoding="utf-8")), cli))
