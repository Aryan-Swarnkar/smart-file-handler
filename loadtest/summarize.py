"""Turn a sampler CSV into a markdown table (Phase 13 battle test).

    uv run python loadtest/sampler.py --minutes 125 --out loadtest/results/soak.csv
    uv run python loadtest/summarize.py loadtest/results/soak.csv --bucket 600

`sampler.py` records one row per minute with the SERVER's view (admission
shedding, interval p95 from the Prometheus histogram, outbox/broker backlog,
pending uploads, container memory). Locust's own CSV is the client's view and
its percentiles are cumulative, which hides the step where a knee happened;
this is the per-interval picture.

Rates are deltas divided by the time actually covered by the bucket, not by the
nominal bucket width: the row at the end of a window carries the interval that
ended there, so a 10-minute bucket of 60 s samples covers 600 s even though it
contains 10 rows.

No third-party dependency: csv + statistics only.
"""

from __future__ import annotations

import argparse
import csv
import statistics
import sys
from pathlib import Path


def _f(row: dict[str, str], key: str) -> float:
    try:
        return float(row.get(key) or 0.0)
    except ValueError:
        return 0.0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("csv_path", type=Path)
    parser.add_argument("--bucket", type=int, default=120, help="seconds per row")
    args = parser.parse_args()

    with args.csv_path.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        print("no samples", file=sys.stderr)
        return 1

    print(
        "| t (min) | req/s | shed % | p95 (s) | pool timeouts | outbox | queue "
        "| pending | done/min | api mem (MB) | worker mem (MB) |"
    )
    print("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")

    bucket: list[dict[str, str]] = []
    bucket_start = _f(rows[0], "elapsed_s")
    # elapsed of the sample BEFORE the bucket: the first row's interval covers
    # the span from here to that row's own timestamp.
    prev_elapsed = bucket_start

    def flush() -> None:
        span = max(1.0, _f(bucket[-1], "elapsed_s") - prev_elapsed)
        requests = sum(_f(r, "requests_interval") for r in bucket)
        shed = sum(_f(r, "shed_interval") for r in bucket)
        p95 = max(_f(r, "p95_interval_s") for r in bucket)
        # Counters: the value at the end of the bucket minus the start. `pool
        # timeouts` is cumulative, so summing samples would multiply it by the
        # number of samples in the bucket.
        pool = max(0.0, _f(bucket[-1], "pool_timeouts") - _f(bucket[0], "pool_timeouts"))
        # Gauges: the peak inside the bucket is what matters.
        outbox = max(_f(r, "outbox_unpublished") for r in bucket)
        queue = max(_f(r, "queue_depth") for r in bucket)
        pending = max(_f(r, "pending_upload") for r in bucket)
        done = _f(bucket[-1], "done") - _f(bucket[0], "done")
        api_mem = [m for m in (_f(r, "api_mem_mb") for r in bucket) if m > 0]
        worker_mem = [m for m in (_f(r, "worker_mem_mb") for r in bucket) if m > 0]
        print(
            f"| {bucket_start / 60:,.0f} | {requests / span:,.1f} "
            f"| {100.0 * shed / max(1.0, requests + shed):,.1f} | {p95:,.2f} "
            f"| {pool:,.0f} | {outbox:,.0f} | {queue:,.0f} | {pending:,.0f} "
            f"| {done / span * 60:,.1f} "
            f"| {statistics.mean(api_mem) if api_mem else 0:,.0f} "
            f"| {statistics.mean(worker_mem) if worker_mem else 0:,.0f} |"
        )

    for row in rows:
        bucket.append(row)
        elapsed = _f(row, "elapsed_s")
        if elapsed - bucket_start < args.bucket and row is not rows[-1]:
            continue
        flush()
        prev_elapsed = elapsed
        bucket = []
        bucket_start = elapsed
    return 0


if __name__ == "__main__":
    sys.exit(main())
