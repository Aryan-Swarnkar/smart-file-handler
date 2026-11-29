# K — Scalability & system design

How this backend behaves as load rises, and why each control exists. The
measured numbers live in [`loadtest/REPORT.md`](../../loadtest/REPORT.md); the
long-range capacity plan lives in [`docs/SCALING.md`](../SCALING.md). This file
is the map from *system-design topic* to *the code that implements it*.

## The capacity model in one paragraph

One API process is one event loop, one 30-connection PostgreSQL pool
(`DB_POOL_SIZE=10` + `DB_MAX_OVERFLOW=20`) and one 4-slot argon2 bulkhead
(`ARGON2_CONCURRENCY=4`). Those three numbers bound everything else: the loop can
hold thousands of coroutines, but only 30 of them can be talking to PostgreSQL at
once and only 4 can be hashing a password at once. Every control below exists to
make the process *refuse* work it cannot finish instead of *queueing* it, because
a queued request that eventually times out is worse for the client than an
immediate "retry shortly" — it burns a connection, a client socket and the
client's own timeout budget.

## 1. Admission control — shed, don't queue

`app/core/admission.py`, wired in `app/main.py` when `MAX_IN_FLIGHT_REQUESTS > 0`
(default 200).

- Pure ASGI middleware; the counter is a plain int mutated on the loop, with no
  `await` between the check and the increment, so there is no race to lock.
- At the cap the API answers `503` + `Retry-After` with the standard error
  envelope (`error.code = "server_busy"`) in milliseconds.
- `/`, `/healthz`, `/readyz` and `/metrics` are exempt. Shedding liveness would
  take the instance out of rotation exactly when an operator needs it.
- `sfh_requests_shed_total` counts refusals, so "is the cap too low?" is a
  metric question, not a guess.
- Per process, not global: N replicas admit N × 200. No shared counter, no
  Redis round-trip on the hot path.

Why 200: it is ~6× the DB pool. Below the pool size the cap would idle
connections; far above it every admitted request past 30 just waits on the pool.
The right way to add capacity is another replica, not a bigger cap.

## 2. Database guardrails

`app/db/session.py`, `app/core/config.py`.

| Control | Setting | Failure it prevents |
|---|---|---|
| Pool ceiling | `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` = 30 | unbounded connections against `max_connections` |
| Bounded wait | `DB_POOL_TIMEOUT_SECONDS=10` | a request waiting forever for a slot |
| Server-side cancel | `DB_STATEMENT_TIMEOUT_MS=30000` | one runaway query holding a connection indefinitely |
| LIFO reuse | `DB_POOL_USE_LIFO=True` | a cold connection parked at the head of the queue |
| Pre-ping + recycle | `pool_pre_ping`, `pool_recycle=1800` | dead sockets after a DB restart / NAT idle timeout |

A pool timeout is overload, not a bug: `app/core/errors.py` maps
`sqlalchemy.exc.TimeoutError` to the same `503 + Retry-After` envelope as
admission control and increments `sfh_db_pool_timeouts_total`. A 500 there would
invite an immediate retry storm; a 503 tells the client to back off.

`statement_timeout` is set as a PostgreSQL `server_settings` value, not a
client-side `command_timeout`: the server cancels the statement and the
connection returns to the pool usable. A client-side timeout leaves PostgreSQL
still working on a query nobody is waiting for.

## 3. Backpressure on the write path

Uploads are the one endpoint that reserves a durable resource before the bytes
exist (`POST /files/init` charges quota and inserts a `pending_upload` row).

- `UPLOAD_TTL_SECONDS=900` — the sweeper reaps abandoned rows and releases the
  reservation.
- `MAX_PENDING_UPLOADS_PER_USER=50` — an account cannot park thousands of
  reservations for 15 minutes and starve everyone else. Checked in
  `FileService.init_upload` before the quota race; a soft check (two simultaneous
  inits can land one row over), which the sweeper corrects.
- The quota itself is one conditional `UPDATE ... WHERE used + n <= quota`, so
  the race for the last free bytes is decided inside PostgreSQL.

## 4. Bounded I/O everywhere

Nothing in the request path is allowed to wait without a ceiling.

- **S3** (`app/services/storage_service.py`): `connect_timeout=5`,
  `read_timeout=30`, 3 attempts, `standard` retry mode. botocore's defaults (60 s
  / 60 s / 5 attempts) would pin a request *and its DB connection* for minutes
  when object storage degrades.
- **ClamAV** (`CLAMAV_CONNECT_TIMEOUT`, `CLAMAV_TIMEOUT`,
  `CLAMAV_STREAM_MAX_BYTES`): an unreachable clamd is retryable, a 10 GB stream
  is not.
- **Celery** (`TASK_SOFT_TIME_LIMIT` < `TASK_HARD_TIME_LIMIT` <
  `BROKER_VISIBILITY_TIMEOUT`): a task is never redelivered while it is still
  running, and a wedged task cannot occupy a worker forever.
- **Request bodies** (`MAX_REQUEST_BODY_BYTES=1 MiB`): upload bytes never pass
  through the API (presigned PUT), so any body past 1 MiB is an attack.

## 5. Blocking work off the event loop

`app/services/security.py`. argon2 is ~100 ms of CPU and 64 MiB per hash. Running
it inline stalls every other request on the loop; running it unbounded exhausts
memory. It therefore runs in a thread via `asyncio.to_thread`, behind a
per-loop `CapacityLimiter(ARGON2_CONCURRENCY=4)`.

The subtle half of that fix is in `app/services/auth.py`: `login()` and
`register()` commit the read transaction *before* hashing. Otherwise a login
burst parks every pooled connection behind the 4-slot bulkhead and takes the
whole API down with it — which is exactly what the first 1 000-user run showed.

## 6. Statelessness → horizontal scale

The API holds no per-request state that another replica would need:

- Access decisions are recomputed per request by `AccessService`; there is no
  authz cache, so a revocation applies on the next request.
- Public-link validity is a database read per request; there is no in-process
  link cache.
- Presigned URLs are signed locally, so any replica can sign for any object.
- Rate-limit counters live in Redis, not in process memory.
- Sessions are JWTs; the refresh-token family is a row.

Consequence: adding a replica adds ~200 admitted requests and 30 connections.
The only shared ceilings are PostgreSQL `max_connections` and Redis; both are
sized in `docs/SCALING.md` for 10k/100k/1M.

## 7. Read path: index seeks, never scans

- Every list endpoint is keyset paginated on `(created_at, id)` (or the folder
  equivalent); `OFFSET` appears nowhere. Deep pages cost the same as page one.
- Search is a generated `tsvector` column with a GIN index plus `pg_trgm` for
  fuzzy names; the query is scoped to owned files, direct grants and granted
  folder subtrees, so the planner never scans the whole `files` table.
- Folder access walks an adjacency list bounded at depth 20 with one recursive
  CTE. An access-depth benchmark (ADR
  [`0003`](../adr/0003-access-check-depth.md)) measured flat latency from depth 1
  to depth 20, so a closure table would have added write cost and invalidation
  bugs for no read gain.

## 8. Async pipeline: the outbox is the only bridge

The API never publishes to Celery. A state change and its `outbox` row are one
transaction; the relay is the single publisher; the worker's state machine uses
conditional `UPDATE ... WHERE status IN (...)` so a duplicate delivery is a
no-op. That gives at-least-once delivery with idempotent effects, without a
distributed transaction.

The relay is deliberately a single publisher: one process owns the claim loop,
which removes the ordering and double-publish questions a multi-publisher design
would raise. It is also the cheapest component to scale later (claim with
`FOR UPDATE SKIP LOCKED`), which is why it is isolated in its own container.

## 9. Graceful degradation

| Dependency down | Behaviour |
|---|---|
| Redis (rate limits) | fail-open with a warning log — availability over strictness; the per-account limiter is a shield, not an invariant |
| ClamAV | task retries with backoff; the file stays `processing` until the sweeper's stuck-file rule fires |
| Object storage | bounded retry, then a retryable error; the reservation is kept because the presigned PUT may still be live |
| PostgreSQL | `/readyz` reports not-ready; requests that cannot get a connection get `503 + Retry-After` |
| Celery broker | outbox rows accumulate; `sfh_outbox_oldest_unpublished_age_seconds` is the alert signal, and nothing is lost |

## 10. Considered and rejected

- **Closure table for folder ancestry** — ADR 0003; measured, not assumed.
- **Celery queue lanes** (separate queues for scan/label/purge) — real isolation,
  but it changes deployment shape (routing, worker commands, relay mapping) for a
  single-worker dev stack. Deferred, documented in `docs/SCALING.md`.
- **Caching authz decisions in-process** — forbidden by the design: it would make
  revocation eventually-consistent and give each replica a different truth.
- **Per-user dedup by reusing an existing object** — cut from the spec; `sha256`
  stays as an integrity check only.
- **A shared in-flight counter in Redis** — a Redis round-trip on every request
  to enforce a limit that is per process anyway.

## 11. What to watch in production

| Signal | Meaning | First action |
|---|---|---|
| `sfh_requests_shed_total` rising | cap reached | add replicas |
| `sfh_db_pool_timeouts_total` rising | pool saturated | check `pg_stat_statements` before raising the pool |
| `sfh_outbox_oldest_unpublished_age_seconds` rising | relay or broker stalled | check relay logs, then broker |
| `sfh_celery_queue_depth` rising | workers under-provisioned or a task wedged | check `sfh_job_duration_seconds` per task |
| `/readyz` 503 | a hard dependency is down | the payload names which one |

Load-test evidence, including the before/after table for the argon2 and
admission work, is in [`loadtest/REPORT.md`](../../loadtest/REPORT.md).
