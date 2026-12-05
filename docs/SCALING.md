# Scaling notes

Plan-only documents. Nothing here is implemented unless the section says so.

## Measured baseline (Phase 12 — implemented, see `loadtest/REPORT.md`)

One API process on the load-test host (i5-12500H, 16 threads, Locust co-resident):

| Quantity | Measured |
|---|---|
| Admitted throughput at saturation | ~49 req/s |
| CPU per request | ~20 ms Python (one core ≈ 50 req/s) |
| DB time per request | 0.1–7.4 ms — the database is not the bottleneck |
| Admitted p50 / p95 | 0.9 s / 2.5 s at `MAX_IN_FLIGHT_REQUESTS=64` |
| Knee (first step that sheds) | **~200 concurrent users**: 62 req/s offered, 51 admitted, 19 % shed, admitted p95 2.3 s (Phase 13 stress run) |
| Admitted ceiling under a 1 200-user step ramp | ~50 req/s, never higher; offered load above the knee becomes 503s, not queue |
| Two-hour soak at the knee (200 users) | **24.7 → 22.5 admitted req/s**, 33.8 → 27.7 % shed, admitted p95 2.39 → 2.17 s, zero `500`s, memory flat (Phase 13 soak) |
| 1 000 active users ≈ 670 req/s → replicas | ~14 |
| Worker throughput (stub ML) | 110 / 227 / 160 files-min at 1 / 2 / 4 workers |

Consequences for the plan below:

1. **Scale out, not up.** The API is stateless (no authz cache, no link cache,
   presigned URLs signed locally, rate limits in Redis), so replicas add
   linearly. The shared ceilings are PostgreSQL `max_connections` and Redis.
2. **Each replica needs a pool.** 14 replicas × 30 connections = 420 > the
   default `max_connections=100`. Either raise it and put PgBouncer in front
   (transaction pooling is compatible: no session state is used outside the
   advisory-locked transactions) or shrink the per-process pool.
3. **Keep the admission cap at or below the pool.** With `MAX_IN_FLIGHT_REQUESTS=64`
   against `pool_size + max_overflow = 30`, ~20 of the 30 connections in use are
   overflow slots, and QueuePool closes an overflow connection on checkin
   whenever the core pool is full — the soak measured **~9.4 new database
   connections per second** from that turnover. It is cheap (a few percent of DB
   CPU) but it is also free to avoid: either size the pool to the cap or lower
   the cap to the pool. Rule of thumb: `MAX_IN_FLIGHT_REQUESTS ≤ pool_size + max_overflow`.
4. **Shedding is the overload policy.** `sfh_requests_shed_total` rising means
   "add replicas", not "raise the cap"; a bigger cap only lengthens the queue.
5. **The pipeline is not the first bottleneck** at this size; worker count can
   stay at 1–2 until the outbox age metric says otherwise.

## What breaks first at 10k / 100k / 1M

"Users" below means **concurrently active** users on the measured mix (≈0.67
req/s each), not registered accounts. The request rates are arithmetic on the
measured ~49 req/s per process; the failure modes are the ones the Phase 12 run
already exercised, moved up by orders of magnitude.

| Tier | Offered | API replicas @49 rps | DB conns @30/replica | Breaks first | Fix, in order |
|---|---:|---:|---:|---|---|
| 10k | ~6 700 req/s | ~137 | ~4 100 | **PostgreSQL `max_connections`** (100 default) — before CPU, before disk | PgBouncer transaction pooling; per-replica pool 30 → 5; raise `max_connections` only behind the pooler; read replica for `GET /files` and `/search` |
| 100k | ~67 000 req/s | ~1 370 | ~41 000 | **Redis** — one single-threaded instance serving both rate-limit buckets and the Celery broker | Split broker and limiter instances; Redis Cluster with buckets sharded by `hash(user_id)`; partition `outbox` by age and purge delivered rows aggressively; quota as an append-only ledger instead of a row update |
| 1M | ~670 000 req/s | ~13 700 | ~410 000 | **The primary's write path** and the operational cost of 14k processes | Cell architecture (regional cells of ~100k users, each with its own PG/Redis/storage); tenant sharding on `user_id`; `audit_log` monthly partitions (already planned above); object-storage lifecycle rules |

Three invariants make this a scale-out story rather than a rewrite:

- **The API holds no state.** Authz and link validity are resolved per request
  (AGENTS.md rule 7), presigned URLs are signed locally, rate limits live in
  Redis. A replica can be added or killed at any time.
- **The outbox is the only bridge.** Adding workers or splitting queues changes
  throughput, not correctness; duplicate delivery is already a no-op.
- **Backpressure already exists.** At every tier the first observable signal is
  `sfh_requests_shed_total` and admitted p95, not a 500 storm. The response is
  "add replicas", never "raise `MAX_IN_FLIGHT_REQUESTS`".

The measured ceilings that move first at each step are therefore: connections
(10k) → Redis throughput (100k) → single-primary writes (1M). None of them is
the API process itself, which is why the plan is horizontal from the start.

## audit_log: monthly range partitions (planned, Phase 10)

`audit_log` is append-only by construction (`AuditService` is the only writer and
`AuditLogRepository` exposes only `insert`). That makes it the one table in the
schema whose growth is purely time-shaped, and the one where an *old* row is worth
strictly less than a new one. Two consequences follow, and the second is the reason
this plan exists at all:

1. **Reads are already selective.** `ix_audit_log_actor_created` serves the only
   query shape (one actor's timeline). Nothing scans the whole table.
2. **Deletes are the real cost.** The v3 retention promise is "keep the forensic
   trail, never purge it" (Q3 is still open — see below), so the table is never
   trimmed. If a compliance ask ever requires expiry, a `DELETE` on a
   hundred-million-row table is a vacuum event, not an operation.

### Target shape (PostgreSQL 16 declarative partitioning)

```sql
-- Parent (no data of its own). PK must include the partition key.
CREATE TABLE audit_log (
    id         bigint      GENERATED BY DEFAULT AS IDENTITY,
    actor_id   uuid        REFERENCES users(id) ON DELETE SET NULL,
    action     varchar(64) NOT NULL,
    details    jsonb       NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);
```

Per month, one partition covering `[month_start, next_month_start)`:

```sql
CREATE TABLE audit_log_2026_11 PARTITION OF audit_log
    FOR VALUES FROM ('2026-11-01T00:00:00Z') TO ('2026-12-01T00:00:00Z');
```

Created ahead of time by the beat sweeper (or by `pg_partman`, if a dependency is
ever approved) — never lazily by the writing transaction: a missing partition makes
the *audit write* fail, and an audit write failing must never abort the business
transaction it is recording.

### Constraints this implies

- **PK becomes composite** `(id, created_at)`. The current `id`-only PK is illegal
  on a partitioned parent. Postgres still enforces `id`-uniqueness *within* a
  partition, which is all an identity sequence needs; the sequence itself must be
  created once on the parent.
- **A global unique index on `id` is not possible** without `created_at`. Nothing
  queries by bare `id` (there is no `GET /audit/{id}` route by design), so this
  costs nothing today.
- **FK to `users` is allowed** (PG 12+ supports FKs *from* a partitioned table).
  `ON DELETE SET NULL` keeps the documented "the log survives account deletion,
  the actor becomes unknown" property, and — unlike a delete-trigger — touches
  only the partitions of the rows it names.
- **Indexes are inherited** per partition. `ix_audit_log_actor_created` becomes a
  local index on every partition; a query for one actor hits only the partitions
  its time range overlaps, and partition pruning is driven by `created_at`.
- **Old months are frozen.** Moving a partition to slower storage (`ALTER TABLE
  ... SET TABLESPACE`) or exporting and `DETACH`-ing it is now an O(1) metadata
  operation instead of a vacuum. This is the capability the plan buys.

### Migration path (when it is scheduled)

1. Rename `audit_log` → `audit_log_legacy`; create the partitioned parent with the
   final name (indexes and FK included).
2. `INSERT INTO audit_log SELECT * FROM audit_log_legacy` in month-sized chunks,
   ordered by `created_at`, so every row lands directly in its target partition.
3. `CREATE TABLE audit_log_<yyyy>_<mm> PARTITION OF audit_log FOR VALUES FROM ...`
   for all historic months and the next two future months.
4. Attach is not needed (step 2 wrote into the parent); verify counts and the
   `actor_id` SET NULL behavior with a scratch user, then drop `audit_log_legacy`.
5. `alembic check` must stay clean: the model in `app/db/models/audit_log.py` gains
   `__table_args__` with the partition clause expressed via
   `postgresql_partition_by="RANGE (created_at)"` plus the composite PK, so the
   autogenerate diff matches the hand-written migration.

This is a maintenance-window migration (one rewrite), not an online one. It is
deferred until a real deployment has a real row count to justify it.

### Why it is not implemented now

- The dev dataset is ~650 audit rows. Partitioning it would be pure ceremony.
- `alembic check` compares partition clauses badly in autogenerate; doing it in the
  same phase as new writers would blur a schema diff with an application change.
- **Q3 is still open:** the user has not decided whether NULL-actor rows
  (failed/unknown-actor events) may ever be purged. Partitioning is the *mechanism*
  that decision would use (detach a month, drop it), but the decision itself is
  outstanding, so no retention code — and no `DELETE`/detach path — exists for
  `audit_log` in v3.

## Trash purge: batching is the scaling story

No partition plan is needed for `files`/`folders`: the purge worker already deletes
`PURGE_BATCH_SIZE` (default 500) files per transaction and commits, so a 100k-file
folder is 200 short lock windows instead of one long one, and the job resumes from
the next batch after a crash. The row goes last, so an interrupted purge never
cascades away files whose `storage.delete` events were not yet written.

One known scaling wart, deliberately not fixed yet: the recursive `trashed` CTE that
backs `GET /trash` and the retention sweep seeds itself from **every** trashed folder
in the database, because the same CTE is shared by the purge primitives (which need
the global subtree). Trees never merge across owners, so each consumer's outer query
is already owner-scoped; the fix when multi-tenant volume arrives is either a partial
index on `folders (deleted_at)` or an owner-scoped seed parameter for the read-only
consumers. At the current scale both are unnecessary.

A second one, found by reading the code during the battle test rather than by a
failure: `FileRepository.select_expired_pending` has **no LIMIT**, so one
`sweep_once` pass reaps every abandoned `pending_upload` row, one S3 `DELETE`
plus one short transaction each. Normal volume is a few hundred rows
(`upload_expires_at` is 15 min out, so the sweep sees ~15 minutes of abandoned
inits), and the task's 90 s soft limit catches the pathological case — it is
retried and resumes, so nothing is lost. But after a long outage, tens of
thousands of rows would be reaped in 90 s slices, and the fix is the same one
the purge path already uses: a `LIMIT` (e.g. `PURGE_BATCH_SIZE`) with the next
sweep picking up the rest. Not fixed here because it has never been the
bottleneck and a code change at the end of a load-test pass would invalidate
the build every measurement in this pass was taken on.
