"""Data-size sweep: endpoint latency at seed preset S / M / L (Phase 12).

Answers "what breaks when the corpus grows" with the same query mix at each
size, so REPORT.md can quote a table instead of a hunch. Three read paths are
timed, each one a different index strategy:

    GET /files                    files (user_id, created_at) keyset, seq scan guard
    GET /search?q=...             tsvector GIN + pg_trgm
    GET /shared-with-me           permissions join, keyset

Paced at `--rps` (default 6) per virtual user: the API's global per-account
bucket is 600/min, so unpaced loops measure the limiter. 429s are waited out
and discarded.

    uv run python loadtest/size_sweep.py --label S --requests 80

Emits one markdown row; the caller accumulates rows per preset.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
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


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round((p / 100) * (len(ordered) - 1))))
    return ordered[k]


async def _get(
    client: httpx.AsyncClient, path: str, params: dict[str, Any], token: str
) -> float:
    headers = {"Authorization": f"Bearer {token}"}
    while True:
        started = time.perf_counter()
        resp = await client.get(path, params=params, headers=headers)
        elapsed_ms = (time.perf_counter() - started) * 1000
        if resp.status_code == 429:
            await asyncio.sleep(float(resp.headers.get("Retry-After", "1")) + 0.05)
            continue
        if resp.status_code != 200:
            raise SystemExit(f"{path}: HTTP {resp.status_code} {resp.text[:200]}")
        return elapsed_ms


async def _login(client: httpx.AsyncClient, email: str, password: str) -> str:
    resp = await client.post(
        "/auth/login", json={"email": email, "password": password}
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


async def main(manifest: dict[str, Any], args: argparse.Namespace) -> None:
    password = manifest["password"]
    users = manifest["users"]
    rng = random.Random(7)
    interval = 1.0 / args.rps
    endpoints = (
        ("GET /files", "/files", lambda: {"limit": 20}),
        (
            "GET /search",
            "/search",
            lambda: {
                "q": rng.choice(["report", "ledger", "design", "invoic", "budget"]),
                "limit": 20,
            },
        ),
        ("GET /shared-with-me", "/shared-with-me", lambda: {"limit": 20}),
    )

    async with httpx.AsyncClient(base_url=args.host, timeout=60) as client:
        # Rotate accounts so no single bucket is drained; 429 handling keeps it
        # correct even if a preset has fewer users than the request count.
        tokens: list[str] = []
        for entry in users[: min(8, len(users))]:
            tokens.append(await _login(client, entry["email"], password))

        print(f"<!-- preset={args.label} -->")
        for label, path, params in endpoints:
            samples: list[float] = []
            for _ in range(args.requests):
                token = tokens[rng.randrange(len(tokens))]
                samples.append(await _get(client, path, params(), token))
                await asyncio.sleep(interval)
            print(
                f"| {args.label} | {label} | {args.requests} | "
                f"{statistics.median(samples):.1f} | {_pct(samples, 95):.1f} | "
                f"{_pct(samples, 99):.1f} | {max(samples):.1f} |"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:8010")
    parser.add_argument("--label", default="S")
    parser.add_argument("--requests", type=int, default=80)
    parser.add_argument("--rps", type=float, default=6.0)
    cli = parser.parse_args()
    asyncio.run(main(json.loads(MANIFEST_PATH.read_text(encoding="utf-8")), cli))
