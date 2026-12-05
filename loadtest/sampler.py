"""One CSV row per minute while a load test runs (Phase 13 battle test).

Locust answers "what did the client see". This answers "what did the server
look like while it happened": admission shedding, pool timeouts, in-flight
count, an approximate p95 from the server histogram (client timeouts never
enter it), outbox backlog, broker depth, file-state counts and container
memory. Without this a 2 h soak can only report that nothing crashed.

    uv run python loadtest/sampler.py --minutes 125 --out loadtest/results/soak-samples.csv

It only reads: /metrics, a few SELECT count(*), `docker stats`, and LLEN.
`--api` defaults to the load stack (:8010) so the dev stack is untouched.
"""

from __future__ import annotations

import argparse
import csv
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

PG = "fin-sm-f-postgres-1"
REDIS = "fin-sm-f-redis-1"
LOAD_DB = "smart_file_handler_load"
QUEUE = "celery"

# Buckets emitted by sfh_http_request_duration_seconds (app/core/metrics.py).
_BUCKET = re.compile(
    r'^sfh_http_request_duration_seconds_bucket\{le="([^"]+)"[^}]*\}\s+([0-9.e+]+)$',
    re.MULTILINE,
)
_SCALAR = re.compile(r"^(sfh_[a-z_]+)(?:\{[^}]*\})?\s+([0-9.e+]+)$", re.MULTILINE)

HEADER = [
    "ts", "elapsed_s", "requests_total", "requests_interval", "shed_total",
    "shed_interval", "pool_timeouts", "in_flight", "p95_s", "p95_interval_s",
    "outbox_unpublished", "queue_depth", "pending_upload", "uploaded",
    "processing", "done", "failed", "quarantined", "api_cpu_pct", "api_mem_mb",
    "worker_cpu_pct", "worker_mem_mb", "relay_mem_mb", "beat_mem_mb",
]


def docker(*args: str) -> str:
    out = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=60, check=False
    )
    if out.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def scalar(metrics: dict[str, float], name: str) -> float:
    return float(metrics.get(name, 0.0))


def p95_from_buckets(buckets: list[tuple[float, float]]) -> float:
    """Linear interpolation inside the bucket that crosses 95 %."""
    if not buckets:
        return 0.0
    buckets.sort()
    total = buckets[-1][1]
    if total <= 0:
        return 0.0
    target = 0.95 * total
    prev_le, prev_cum = 0.0, 0.0
    for le, cum in buckets:
        if cum >= target:
            if le == float("inf"):
                return prev_le
            span = cum - prev_cum
            if span <= 0:
                return le
            return prev_le + (le - prev_le) * ((target - prev_cum) / span)
        prev_le, prev_cum = le, cum
    return buckets[-1][0]


def api_sample(
    client: httpx.Client, api: str
) -> tuple[dict[str, float], dict[float, float]]:
    text = client.get(f"{api}/metrics", timeout=10).text
    scalars: dict[str, float] = {}
    for name, value in _SCALAR.findall(text):
        # Counters/histograms are summed across label sets; gauges have one.
        scalars[name] = scalars.get(name, 0.0) + float(value)
    # Bucket -> cumulative count. Keys are the `le` bound (inf for +Inf).
    buckets: dict[float, float] = {}
    for le, cum in _BUCKET.findall(text):
        key = float("inf") if le == "+Inf" else float(le)
        buckets[key] = buckets.get(key, 0.0) + float(cum)
    return scalars, buckets


def db_sample() -> dict[str, int]:
    sql = (
        "SELECT "
        "(SELECT count(*) FROM outbox WHERE published_at IS NULL), "
        "(SELECT count(*) FROM files WHERE status = 'pending_upload'), "
        "(SELECT count(*) FROM files WHERE status = 'uploaded'), "
        "(SELECT count(*) FROM files WHERE status = 'processing'), "
        "(SELECT count(*) FROM files WHERE status = 'done'), "
        "(SELECT count(*) FROM files WHERE status = 'failed'), "
        "(SELECT count(*) FROM files WHERE status = 'quarantined')"
    )
    row = docker("exec", PG, "psql", "-U", "postgres", "-d", LOAD_DB, "-tAc", sql)
    values = [int(v) for v in row.replace("|", " ").split()]
    keys = [
        "outbox_unpublished",
        "pending_upload",
        "uploaded",
        "processing",
        "done",
        "failed",
        "quarantined",
    ]
    return dict(zip(keys, values, strict=True))


def queue_depth() -> int:
    out = docker("exec", REDIS, "redis-cli", "-n", "1", "LLEN", QUEUE)
    return int(out or 0)


def container_stats(names: list[str]) -> dict[str, tuple[float, float]]:
    out = docker(
        "stats", "--no-stream", "--format",
        "{{.Name}} {{.CPUPerc}} {{.MemUsage}}",
    )
    stats: dict[str, tuple[float, float]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[0] not in names:
            continue
        cpu = float(parts[1].rstrip("%"))
        mem = parts[2].split("/")[0].strip()
        value = float(mem.rstrip("MiB")) if mem.endswith("MiB") else 0.0
        if mem.endswith("GiB"):
            value = float(mem.rstrip("GiB")) * 1024
        stats[parts[0]] = (cpu, value)
    return stats


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8010")
    parser.add_argument("--minutes", type=int, default=120)
    parser.add_argument("--every", type=int, default=60)
    parser.add_argument("--out", default="loadtest/results/samples.csv")
    parser.add_argument(
        "--once", action="store_true", help="one sample then exit (smoke check)"
    )
    args = parser.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.minutes * 60
    names = [
        "sfh-load-api", "sfh-load-worker-1", "sfh-load-worker-2",
        "sfh-load-relay", "sfh-load-beat",
    ]

    with out.open("w", newline="", encoding="utf-8") as fh, httpx.Client() as client:
        writer = csv.writer(fh)
        writer.writerow(HEADER)
        fh.flush()
        started = time.monotonic()
        prev_buckets: dict[float, float] = {}
        prev_requests = 0
        prev_shed = 0
        have_prev = False
        while time.monotonic() < deadline:
            row: dict[str, Any] = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
            row["elapsed_s"] = round(time.monotonic() - started, 1)
            try:
                m, buckets = api_sample(client, args.api)
                requests_total = int(scalar(m, "sfh_http_requests_total"))
                shed_total = int(scalar(m, "sfh_requests_shed_total"))
                # Cumulative buckets give a cumulative p95; differencing two
                # snapshots gives the p95 of THIS interval, which is what a
                # step-ramp knee table needs.
                delta = [
                    (le, buckets.get(le, 0.0) - prev_buckets.get(le, 0.0))
                    for le in sorted(buckets)
                ]
                row.update(
                    requests_total=requests_total,
                    requests_interval=(
                        requests_total - prev_requests if have_prev else 0
                    ),
                    shed_total=shed_total,
                    shed_interval=shed_total - prev_shed if have_prev else 0,
                    pool_timeouts=int(scalar(m, "sfh_db_pool_timeouts_total")),
                    in_flight=int(scalar(m, "sfh_http_requests_in_flight")),
                    p95_s=round(p95_from_buckets(list(buckets.items())), 3),
                    p95_interval_s=(
                        round(p95_from_buckets(delta), 3) if have_prev else 0.0
                    ),
                )
                prev_buckets, prev_requests, prev_shed = (
                    buckets,
                    requests_total,
                    shed_total,
                )
                have_prev = True
            except Exception as exc:  # the API may be down: that is a datum
                row["p95_s"] = f"api_error:{type(exc).__name__}"
            try:
                row.update(db_sample())
            except Exception as exc:
                row["outbox_unpublished"] = f"db_error:{type(exc).__name__}"
            try:
                row["queue_depth"] = queue_depth()
            except Exception:
                row["queue_depth"] = -1
            try:
                st = container_stats(names)
                row["api_cpu_pct"] = st.get("sfh-load-api", (0, 0))[0]
                row["api_mem_mb"] = st.get("sfh-load-api", (0, 0))[1]
                row["worker_cpu_pct"] = round(
                    st.get("sfh-load-worker-1", (0, 0))[0]
                    + st.get("sfh-load-worker-2", (0, 0))[0],
                    2,
                )
                row["worker_mem_mb"] = round(
                    st.get("sfh-load-worker-1", (0, 0))[1]
                    + st.get("sfh-load-worker-2", (0, 0))[1],
                    1,
                )
                row["relay_mem_mb"] = st.get("sfh-load-relay", (0, 0))[1]
                row["beat_mem_mb"] = st.get("sfh-load-beat", (0, 0))[1]
            except Exception:
                pass
            writer.writerow([row.get(k, "") for k in HEADER])
            fh.flush()
            if args.once:
                break
            time.sleep(args.every)

    print(f"sampled {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
