"""Prometheus instruments for the API, the relay and the Celery worker.

One module, one registry (the prometheus_client default), because Phase 11's
checkpoint is a single scrape endpoint per process that a shared dashboard can
join: `http_*` from the API, `sfh_outbox_*` + `sfh_celery_queue_depth` from the
relay (the only process that both owns the outbox loop and the broker
connection), and `sfh_job_*` from the worker.

Cardinality is bounded on purpose: the HTTP `route` label is the endpoint
function name (or a UUID-normalised path for unmatched requests), never a raw
path — a file-id label would mint one series per upload and take down
Prometheus before it ever helped.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from typing import ParamSpec, TypeVar

from prometheus_client import Counter, Gauge, Histogram
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import QueuePool
from starlette.types import Scope

# Latency buckets: 5 ms .. 10 s. Auth (argon2) lands in 50-250 ms, uploads and
# searches in the tens of ms, and the tail is what a load test needs to see.
_LATENCY_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

HTTP_REQUESTS = Counter(
    "sfh_http_requests_total",
    "HTTP responses by method, route label and status class.",
    ["method", "route", "status"],
)
HTTP_REQUEST_DURATION = Histogram(
    "sfh_http_request_duration_seconds",
    "HTTP request latency by method and route label.",
    ["method", "route"],
    buckets=_LATENCY_BUCKETS,
)
HTTP_IN_FLIGHT = Gauge(
    "sfh_http_requests_in_flight",
    "Requests currently being handled by this process.",
)
RATE_LIMITED = Counter(
    "sfh_rate_limited_total",
    "Requests rejected by a token bucket, by surface.",
    ["surface"],
)
QUOTA_REJECTIONS = Counter(
    "sfh_quota_rejections_total",
    "Uploads refused because the owner's storage quota was exhausted.",
)
REQUESTS_SHED = Counter(
    "sfh_requests_shed_total",
    "Requests answered 503 by admission control because the process was full.",
)
DB_POOL_TIMEOUTS = Counter(
    "sfh_db_pool_timeouts_total",
    "Requests that could not get a pooled DB connection before the wait timeout.",
)

OUTBOX_OLDEST_UNPUBLISHED_AGE = Gauge(
    "sfh_outbox_oldest_unpublished_age_seconds",
    "Age of the oldest outbox row the relay has not published yet (0 = empty).",
)
OUTBOX_UNPUBLISHED_ROWS = Gauge(
    "sfh_outbox_unpublished_rows",
    "Outbox rows still waiting for the relay.",
)
CELERY_QUEUE_DEPTH = Gauge(
    "sfh_celery_queue_depth",
    "Messages waiting in the Celery broker queue (LLEN).",
)

JOB_DURATION = Histogram(
    "sfh_job_duration_seconds",
    "Celery task wall time by task name and outcome.",
    ["task", "status"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
)
JOB_FAILURES = Counter(
    "sfh_job_failures_total",
    "Terminal task failures by task name and short reason.",
    ["task", "reason"],
)

def route_label(scope: Scope) -> str:
    """Bounded route label: endpoint name, else a single constant.

    Starlette puts the matched endpoint into the scope before calling it, so
    every routed request gets its function name. Anything unrouted (404, a
    method mismatch, a request rejected before routing) collapses into ONE
    ``unmatched`` series: the path itself is attacker-controlled, and using it
    — even with UUIDs masked — would let a scanner mint a new Prometheus series
    per request and exhaust memory.
    """
    endpoint = scope.get("endpoint")
    name = getattr(endpoint, "__name__", None)
    if isinstance(name, str) and name:
        return name
    return "unmatched"


def is_metrics_path(scope: Scope) -> bool:
    return scope.get("path") == "/metrics"


_pool_metrics_registered = False


def register_db_pool_metrics(engine: AsyncEngine) -> None:
    """Expose SQLAlchemy pool depth at scrape time (set_function, no polling).

    The API's engine is a QueuePool; the relay/worker engines are NullPool
    (created per task) and deliberately get no series — a pooled-connection
    gauge for a pool that never pools would be a lie.
    """
    global _pool_metrics_registered
    if _pool_metrics_registered:
        return
    pool = engine.pool
    if not isinstance(pool, QueuePool):
        return
    typed = pool
    # One gauge per state keeps the dashboard query trivial:
    #   sum by (state) (sfh_db_pool_connections)
    gauge = Gauge(
        "sfh_db_pool_connections",
        "SQLAlchemy pool connections by state.",
        ["state"],
    )
    for state, reader in (
        ("checked_out", typed.checkedout),
        ("size", typed.size),
        ("overflow", typed.overflow),
    ):
        gauge.labels(state=state).set_function(reader)
    _pool_metrics_registered = True


@contextmanager
def job_timer(task: str) -> Iterator[dict[str, str]]:
    """Time one task body and record its outcome.

    Yields a mutable dict so the body can mark `status="retry"` (it is about to
    raise Celery's Retry, which is an exception but not a failure). Any
    unmarked exception is recorded as `error`.
    """
    outcome: dict[str, str] = {"status": "success"}
    started = time.perf_counter()
    try:
        yield outcome
    except BaseException:
        if outcome["status"] == "success":
            outcome["status"] = "error"
        raise
    finally:
        JOB_DURATION.labels(task=task, status=outcome["status"]).observe(
            time.perf_counter() - started
        )


def record_job_failure(task: str, reason: str) -> None:
    """Count a terminal failure with a bounded reason label."""
    safe = re.sub(r"[^a-zA-Z0-9_.:-]", "_", reason)[:64] or "unknown"
    JOB_FAILURES.labels(task=task, reason=safe).inc()


_P = ParamSpec("_P")
_R = TypeVar("_R")


def timed_job(task_name: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Decorator form of ``job_timer`` for Celery task bodies.

    A retry raises Celery's `Retry` exception, so it lands as `status=error`
    in the duration histogram; terminal failures additionally bump
    ``sfh_job_failures_total`` at their own call sites (where the reason is
    known).
    """

    def decorator(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        @wraps(fn)
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            with job_timer(task_name):
                return fn(*args, **kwargs)

        return wrapper

    return decorator
