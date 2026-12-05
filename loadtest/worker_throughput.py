"""Pipeline throughput: uploads -> `done`, for 1 / 2 / 4 workers (Phase 12).

Uploads N files through the real API, then waits until every one reaches a
terminal state. The number reported is "files/min processed by the worker
pool", not API throughput - that is locust's job.

Run once per worker count, against the load stack:

    uv run python loadtest/worker_throughput.py --files 200 --workers 1
    uv run python loadtest/worker_throughput.py --files 200 --workers 2

`--workers` is only a LABEL for the table; scaling the containers is the
caller's job (loadtest/run.ps1 worker-bench does both). ML_STUB=1 is assumed:
the spec's real-model matrix is a separate, gated run and must not be mixed
with a 16 GB host running the full stack + locust.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

MANIFEST_PATH = Path(
    os.environ.get(
        "LOADTEST_MANIFEST", Path(__file__).resolve().parent / ".seed-s.json"
    )
)
UPLOAD_CONCURRENCY = 8


async def _login(client: httpx.AsyncClient, email: str, password: str) -> str:
    resp = await client.post(
        "/auth/login", json={"email": email, "password": password}
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


async def _wait_out_429(resp: httpx.Response) -> None:
    """The per-account bucket is 600/min; honour Retry-After, then retry."""
    if resp.status_code == 429:
        await asyncio.sleep(float(resp.headers.get("Retry-After", "1")) + 0.05)


async def _one_upload(
    client: httpx.AsyncClient, tokens: list[str], slot: int, size_bytes: int
) -> str:
    headers = {"Authorization": f"Bearer {tokens[slot % len(tokens)]}"}
    body = uuid.uuid4().bytes + os.urandom(size_bytes - 16)
    while True:
        init = await client.post(
            "/files/init",
            json={
                "filename": f"throughput-{uuid.uuid4().hex[:10]}.bin",
                "content_type": "application/octet-stream",
                "size": len(body),
            },
            headers=headers,
        )
        if init.status_code == 429:
            await _wait_out_429(init)
            continue
        init.raise_for_status()
        break
    payload = init.json()
    put = await client.put(payload["upload_url"], content=body)
    put.raise_for_status()
    while True:
        done = await client.post(
            f"/files/{payload['file_id']}/complete", headers=headers
        )
        if done.status_code == 429:
            await _wait_out_429(done)
            continue
        done.raise_for_status()
        break
    return payload["file_id"]


async def main(manifest: dict[str, Any], args: argparse.Namespace) -> None:
    password = manifest["password"]

    async with httpx.AsyncClient(base_url=args.host, timeout=120) as client:
        # Several accounts: 200 uploads go through ~400 API calls, and one
        # account's 600/min bucket would otherwise 429 mid-run.
        accounts = manifest["users"][:8]
        tokens = [
            await _login(client, entry["email"], password) for entry in accounts
        ]

        sem = asyncio.Semaphore(UPLOAD_CONCURRENCY)
        started = time.perf_counter()

        async def guarded(slot: int) -> tuple[str, int]:
            async with sem:
                return (
                    await _one_upload(client, tokens, slot, args.size * 1024),
                    slot,
                )

        uploaded = await asyncio.gather(*(guarded(i) for i in range(args.files)))
        file_ids = [fid for fid, _ in uploaded]
        submit_seconds = time.perf_counter() - started

        # Poll an owner's file with the owner's token: a file is 404 to
        # everyone else, which keeps the access check honest.
        pending = dict(uploaded)
        deadline = time.time() + args.timeout
        while pending and time.time() < deadline:
            await asyncio.sleep(5.0)
            for fid, slot in list(pending.items()):
                try:
                    resp = await client.get(
                        f"/files/{fid}",
                        headers={
                            "Authorization": f"Bearer {tokens[slot % len(tokens)]}"
                        },
                    )
                except httpx.TransportError:
                    # uvicorn closes an idle keep-alive connection after 5 s and
                    # this loop sleeps 5 s, so reusing the socket races the
                    # close (httpx.RemoteProtocolError). One dropped connection
                    # is not a stuck file - retry on the next tick.
                    continue
                if resp.status_code == 429:
                    # Polling 200 files every 5 s is 2 400 req/min spread over
                    # 8 accounts; a burst can still clip one bucket.
                    continue
                resp.raise_for_status()
                if resp.json()["status"] in ("done", "failed", "quarantined"):
                    pending.pop(fid, None)

    total = time.perf_counter() - started
    processed = len(file_ids) - len(pending)
    print(
        f"workers={args.workers} files={args.files} submitted_in={submit_seconds:.1f}s "
        f"terminal={processed} stuck={len(pending)} "
        f"total={total:.1f}s rate={processed / (total / 60):.1f} files/min"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:8010")
    parser.add_argument("--files", type=int, default=200)
    parser.add_argument("--workers", type=int, required=True, help="label only")
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument(
        "--size",
        type=int,
        default=8,
        help="file size in KiB (a bigger file widens the 'processing' window)",
    )
    cli = parser.parse_args()
    asyncio.run(
        main(json.loads(MANIFEST_PATH.read_text(encoding="utf-8")), cli)
    )
