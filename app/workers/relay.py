"""Outbox -> Celery relay loop.

One claim->send->stamp cycle per poll, made crash-safe:

1. claim_unpublished(): SELECT ... FOR UPDATE SKIP LOCKED small batch +
   attempts++, committed BEFORE any broker I/O — row locks never span a
   network call, and a crash here costs only an attempts tick.
2. send each claimed row to Celery via asyncio.to_thread (kombu is sync;
   the relay's event loop must never block on it — AGENTS.md rule 8). The
   first hard send failure aborts the rest of the batch: the broker is
   almost certainly down and the remaining sends would fail identically.
3. stamp_published(ids): the crash window between 2 and 3 republishes the
   row later — a duplicate delivery, made harmless by idempotent tasks.

Safe to run multiple relay instances: SKIP LOCKED hands each claim a
disjoint set at that instant, and any overlap beyond it is just another
duplicate delivery.

No attempts cap, deliberately: the only realistic send failure is broker
downtime, and a cap would strand EVERY unpublished row after a long outage
(manual recovery is strictly worse than unbounded retries). Log severity
escalates instead (WARNING < 20 attempts, ERROR from then on).

Dead-lettering by log: unknown event_type and payloads without a file_id
are stamped published so they stop churning every poll; the ERROR log is
the operator signal, the outbox row keeps the payload for forensics.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

from celery import Celery
from opentelemetry import trace
from opentelemetry.trace import SpanKind
from prometheus_client import start_http_server
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.metrics import (
    CELERY_QUEUE_DEPTH,
    OUTBOX_OLDEST_UNPUBLISHED_AGE,
    OUTBOX_UNPUBLISHED_ROWS,
)
from app.core.tracing import (
    configure_tracing,
    extract_trace_context,
    instrument_celery,
)
from app.repositories.outbox import OutboxClaim, OutboxRepository
from app.workers.celery_app import celery_app
from app.workers.pause import pipeline_clear

logger = get_logger(__name__)
tracer = trace.get_tracer(__name__)

# The relay's task-mapping. `file.*` events carry file_id (the state
# machine re-derives everything else from the row); `storage.delete` carries
# the storage_key itself (Phase 7 quarantine; Phase 10 batched deletes).
# `folder.purge` / `file.purge` carry the target id (Phase 10: the worker
# batches the actual row/object removal). Anything unmapped, or a payload
# missing its key, is dead-lettered by log — never silently dropped, never
# churned forever.
FILE_EVENTS: tuple[str, ...] = ("file.uploaded", "file.reprocess")
PURGE_EVENTS: dict[str, str] = {"folder.purge": "purge_folder", "file.purge": "purge_file"}


def _build_send(claim: OutboxClaim) -> tuple[str, dict[str, str]] | None:
    """event_type + payload -> (task_name, kwargs); None = dead-letter by
    log (stamped published, ERROR logged, payload kept for forensics)."""
    payload = claim.payload if isinstance(claim.payload, dict) else {}
    if claim.event_type in FILE_EVENTS:
        file_id = payload.get("file_id")
        if isinstance(file_id, str) and file_id:
            return "process_file", {"file_id": file_id}
        logger.error(
            "relay_malformed_payload", outbox_id=claim.id, event_type=claim.event_type
        )
        return None
    if claim.event_type in PURGE_EVENTS:
        key = "folder_id" if claim.event_type == "folder.purge" else "file_id"
        item_id = payload.get(key)
        if isinstance(item_id, str) and item_id:
            return PURGE_EVENTS[claim.event_type], {key: item_id}
        logger.error(
            "relay_malformed_payload", outbox_id=claim.id, event_type=claim.event_type
        )
        return None
    if claim.event_type == "storage.delete":
        storage_key = payload.get("storage_key")
        if isinstance(storage_key, str) and storage_key:
            return "delete_object", {"storage_key": storage_key}
        logger.error(
            "relay_malformed_payload", outbox_id=claim.id, event_type=claim.event_type
        )
        return None
    logger.error("relay_unknown_event_type", outbox_id=claim.id, event_type=claim.event_type)
    return None


def _log_send_failure(claim: OutboxClaim, exc: Exception) -> None:
    """Severity escalates with attempts (no cap -> escalating logs instead)."""
    log = logger.warning if claim.attempts < 20 else logger.error
    log(
        "relay_send_failed",
        outbox_id=claim.id,
        event_type=claim.event_type,
        attempts=claim.attempts,
        error=str(exc)[:200],
    )


def _trace_headers(claim: OutboxClaim) -> dict[str, str]:
    """Carry the API's W3C context into the broker message.

    Celery's instrumentation injects its own (child) traceparent into this
    dict when it is non-empty, which is exactly what chains relay -> worker
    onto the upload trace.
    """
    payload = claim.payload if isinstance(claim.payload, dict) else {}
    traceparent = payload.get("traceparent")
    if isinstance(traceparent, str) and traceparent:
        return {"traceparent": traceparent}
    return {}


async def _cycle(engine: AsyncEngine, broker: Celery) -> int:
    """One pass. Returns the number of rows published (stamped)."""
    settings = get_settings()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    # 1. Claim + attempts++ committed before ANY broker I/O.
    async with factory() as session:
        claims = await OutboxRepository(session).claim_unpublished(
            limit=settings.RELAY_BATCH_SIZE
        )
        await session.commit()
    if not claims:
        return 0

    published_ids: list[int] = []
    for claim in claims:
        send = _build_send(claim)
        if send is None:
            published_ids.append(claim.id)  # dead-letter by log: stop the churn
            continue
        task_name, kwargs = send
        headers = _trace_headers(claim)
        try:
            # 2. kombu is synchronous — never block the loop on it. The span
            # stays current in the worker thread (contextvars are copied by
            # asyncio.to_thread), so Celery's client instrumentation injects
            # a child traceparent into `headers` and the worker continues the
            # SAME trace as the uploading request.
            parent = extract_trace_context(claim.payload)
            with tracer.start_as_current_span(
                "outbox.publish",
                context=parent,
                kind=SpanKind.PRODUCER,
                attributes={
                    "messaging.system": "celery",
                    "messaging.destination.name": task_name,
                    "sfh.outbox.id": claim.id,
                    "sfh.outbox.event_type": claim.event_type,
                },
            ):
                await asyncio.to_thread(
                    broker.send_task,
                    task_name,
                    kwargs=kwargs,
                    headers=headers or None,
                )
        except Exception as exc:
            _log_send_failure(claim, exc)
            break  # broker down: the rest of the batch would fail identically
        published_ids.append(claim.id)

    if not published_ids:
        return 0
    # 3. Stamp what was sent. Crash between 2 and 3 -> republish (duplicate).
    async with factory() as session:
        stamped = await OutboxRepository(session).stamp_published(published_ids)
        await session.commit()
    return stamped


async def _sample_metrics(engine: AsyncEngine, redis: Redis, queue: str) -> None:
    """Refresh the relay-owned gauges (outbox lag/count, broker queue depth).

    Best-effort: a scrape-time DB/Redis hiccup must never stop the relay, so
    failures are logged at debug and the gauges keep their last value.
    """
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            count, age = await OutboxRepository(session).unpublished_stats()
        OUTBOX_UNPUBLISHED_ROWS.set(count)
        OUTBOX_OLDEST_UNPUBLISHED_AGE.set(age)
    except Exception as exc:  # DB down: keep serving, log quietly
        logger.debug("relay_metrics_db_failed", error=str(exc)[:200])
    try:
        CELERY_QUEUE_DEPTH.set(float(await redis.llen(queue)))
    except (RedisError, OSError) as exc:
        logger.debug("relay_metrics_redis_failed", error=str(exc)[:200])


async def main() -> None:
    settings = get_settings()
    configure_logging(level=settings.LOG_LEVEL, log_format=settings.LOG_FORMAT)
    provider = configure_tracing(settings, "smart-file-handler-relay")
    instrument_celery(provider)
    queue = str(celery_app.conf.task_default_queue or "celery")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # non-POSIX dev runs
            loop.add_signal_handler(sig, stop.set)

    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    redis = Redis.from_url(
        settings.REDIS_URL, decode_responses=True, socket_connect_timeout=2
    )
    httpd = None
    try:
        httpd, _ = start_http_server(
            settings.RELAY_METRICS_PORT, addr="0.0.0.0"
        )
    except OSError as exc:
        logger.warning(
            "relay_metrics_port_unavailable",
            port=settings.RELAY_METRICS_PORT,
            error=str(exc)[:200],
        )
    logger.info(
        "relay_started",
        poll_seconds=settings.RELAY_POLL_SECONDS,
        batch_size=settings.RELAY_BATCH_SIZE,
        metrics_port=settings.RELAY_METRICS_PORT,
    )
    next_sample = 0.0
    try:
        while not stop.is_set():
            try:
                # Pause gate: a session-level advisory lock holder (operator
                # maintenance, or the test harness — see workers/pause.py)
                # stops NEW claims; in-flight cycles finish normally.
                if await pipeline_clear():
                    await _cycle(engine, celery_app)
                else:
                    logger.debug("relay_paused")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("relay_cycle_failed")
            if loop.time() >= next_sample:
                await _sample_metrics(engine, redis, queue)
                next_sample = loop.time() + settings.METRICS_SAMPLE_SECONDS
            try:
                # Sleep that doubles as a responsive shutdown wait.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop.wait(), timeout=settings.RELAY_POLL_SECONDS
                    )
            except asyncio.CancelledError:
                raise
    finally:
        await redis.aclose()
        await engine.dispose()
        if httpd is not None:
            httpd.shutdown()
        logger.info("relay_stopped")


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):  # interactive dev runs
        asyncio.run(main())
