# Operations runbook

What to do when something looks wrong. This covers the compose stack and the
disposable load stack; it does **not** cover deployment (VPS, TLS, public URL),
which is out of scope for this project.

Everything here assumes the dev host names: `fin-sm-f-postgres-1`,
`fin-sm-f-redis-1`, `fin-sm-f-s3-1`, `fin-sm-f-api-1`, `fin-sm-f-worker-1`,
`fin-sm-f-relay-1`, `fin-sm-f-beat-1`, `fin-sm-f-clamav-1`.

## 0. Sixty-second triage

```powershell
curl.exe -s http://127.0.0.1:8000/healthz          # process is alive
curl.exe -s http://127.0.0.1:8000/readyz           # needs OPS_TOKEN if set
docker compose ps                                   # restart loops are visible here
docker compose logs --since 10m --tail 50 api
```

`/healthz` must stay answerable during overload; that is the whole point of
admission control. `/readyz` returns `503` and names the failing dependency:

```json
{"status": "unavailable", "checks": {"redis": "up", "db": "down", "s3": "up"}}
```

## 1. Where the numbers live

| Process | Endpoint | What only it knows |
|---|---|---|
| API | `:8000/metrics` | request rates/latency, shed count, pool timeouts, rate-limit rejections, quota rejections |
| Relay | `:9102/metrics` | outbox backlog, outbox age, broker queue depth |
| Worker | `:9101/metrics` | job duration and terminal failures by task |

`/metrics` and detailed `/readyz` are bearer-gated when `OPS_TOKEN` is set
(required in production, open on the loopback-bound dev stack).

**Alert rules ship with the overlay.** `deploy/observability/rules/sfh-alerts.yml`
encodes the thresholds in §2 (API/relay/worker down, stalled outbox, queue
backlog, terminal job failures, unexpected 5xx, pool timeouts, sustained
shedding). Prometheus evaluates them every 30 s and shows firing alerts at
`http://127.0.0.1:9090/alerts`; the `for:` durations are chosen so a burst of
503s during a spike does not page anyone, while a quarter of an hour of
shedding does. No Alertmanager is shipped — routing (who gets paged) is a
deployment decision, and the rules work without one.

## 2. Signal → meaning → action

| Signal | Healthy | Meaning | Action |
|---|---|---|---|
| `sfh_requests_shed_total` | near 0 | admission control refused work because every slot was busy | **add API replicas**; do not raise `MAX_IN_FLIGHT_REQUESTS` (it only lengthens the queue) |
| `sfh_db_pool_timeouts_total` | 0 | requests waited `DB_POOL_TIMEOUT_SECONDS` and got `503 server_busy` | §3.2 |
| `sfh_http_requests_in_flight` | < cap | current concurrency | if pinned at the cap, it is overload |
| `sfh_http_request_duration_seconds` p95 | < 1 s locally | admitted latency | compare with the shedding rate before changing anything |
| `sfh_outbox_unpublished_rows` | ~0 | rows the relay has not published | §3.3 |
| `sfh_outbox_oldest_unpublished_age_seconds` | < 10 s | age of the oldest unpublished row | §3.3 |
| `sfh_celery_queue_depth` | ~0 | messages waiting for workers | add workers only if job duration is stable |
| `sfh_job_failures_total` | ~0 | terminal task failures | read `reason`, then §3.4 |
| `sfh_rate_limited_total` | expected under abuse | token bucket rejections by surface | if it spikes for everyone, check for a client retry storm |
| `sfh_quota_rejections_total` | expected | upload refused: account out of quota | user-facing, not an incident |

## 3. Incident playbooks

### 3.1 Overload (shedding and p95 rising)

1. Confirm it is overload, not a slow dependency: `sfh_requests_shed_total`
   rises while admitted p95 stays bounded (that is correct behaviour).
2. Add replicas. The API is stateless; nothing else changes.
3. If p95 rises *and* pool timeouts rise, it is the database path → §3.2.

### 3.2 Database saturation

```powershell
docker exec fin-sm-f-postgres-1 psql -U postgres -d smart_file_handler -c @"
SELECT pid, state, now() - xact_start AS xact_age, left(query, 80) AS query
FROM pg_stat_activity
WHERE datname = current_database() AND state <> 'idle'
ORDER BY xact_start NULLS LAST LIMIT 20;
"@
```

- Rows `idle in transaction` with a large age are the failure mode Phase 12
  fixed (a connection held across a wait). Find the query and release it
  earlier; do not just raise the pool.
- `statement_timeout` cancels runaway statements after
  `DB_STATEMENT_TIMEOUT_MS` (30 s default).
- If the pool is genuinely too small for the replica count, put PgBouncer in
  front (transaction pooling is compatible) instead of raising
  `max_connections` blindly.

### 3.3 Outbox lag (files stuck in `uploaded`)

```powershell
docker exec fin-sm-f-postgres-1 psql -U postgres -d smart_file_handler -c @"
SELECT count(*) FILTER (WHERE published_at IS NULL) AS unpublished,
       min(created_at) FILTER (WHERE published_at IS NULL) AS oldest
FROM outbox;
"@
docker compose logs --since 10m --tail 50 relay
```

- Relay down → start it. Publishing is at-least-once; duplicates are no-ops.
- Broker (Redis) down → the relay retries; nothing is lost because the row is
  only stamped after a successful publish.
- Queue deep but rows published → workers are the bottleneck → §3.4.

### 3.4 Files stuck in `processing`

```powershell
docker exec fin-sm-f-postgres-1 psql -U postgres -d smart_file_handler -c @"
SELECT status, count(*) FROM files GROUP BY status ORDER BY 2 DESC;
SELECT id, status, updated_at FROM files
WHERE status = 'processing' AND updated_at < now() - interval '10 minutes';
"@
docker compose logs --since 10m --tail 80 worker
```

- Worker down or crash-looping → `docker compose ps worker`, then logs.
- ClamAV down → scans fail after bounded retries and the file ends `failed`,
  not stuck. `docker exec fin-sm-f-clamav-1 clamdcheck.sh`.
- The beat sweeper resets rows stuck longer than `STUCK_FILE_MINUTES` (10), so
  a transient crash self-heals; repeated resets mean a real bug.

### 3.5 Object storage outage

`/readyz` shows `"s3": "down"`. Presigned URL generation is local and keeps
working; actual PUT/GET fails. Timeouts are bounded (`S3_CONNECT_TIMEOUT`,
`S3_READ_TIMEOUT`) so requests fail instead of pinning connections. The probe
itself is bounded too (`READINESS_CHECK_TIMEOUT_SECONDS`, default 2 s): with
the store stopped behind Docker's proxy the TCP connect still succeeds and the
request hangs, so before that budget existed `/readyz` took 23.5 s to say
`s3: down`. Do not restart the API — it is not the problem. Check the
container, then re-run `/readyz`.

### 3.6 Redis outage

**The rate limiter fails open** (`app/core/ratelimit.py`): on `RedisError` it
logs `rate_limiter_unavailable` and allows the request. That is a deliberate
availability-over-strictness trade-off — during a Redis outage the service
still works, but per-account limits are not enforced. Restore Redis first;
the next request re-applies limits, because there is no authz or limit cache.

The Celery broker is also Redis. If it is down, outbox rows accumulate
(§3.3) but nothing is lost.

### 3.7 Disk full

PostgreSQL and object storage share the host. `docker system df`,
`docker compose logs postgres` for write errors. Free space before anything
else: failed writes can leave a file `processing` (the sweeper retries) and
audit writes will start failing transactions.

### 3.8 Auth is broken for everyone

- `401` everywhere: `SECRET_KEY` changed (all tokens invalid) or the clock
  jumped. Verify `GET /auth/me` with a fresh login.
- `403`/`401` on `/metrics` and `/readyz`: `OPS_TOKEN` is set and the caller
  did not send it.

## 4. Backup and restore

PostgreSQL is the source of truth for metadata (object keys live in it).

```powershell
# 1. dump (custom format, consistent snapshot, no downtime)
docker exec fin-sm-f-postgres-1 pg_dump -U postgres -Fc -d smart_file_handler -f /tmp/sfh.dump
docker cp fin-sm-f-postgres-1:/tmp/sfh.dump .\backups\sfh-$(Get-Date -Format yyyyMMdd-HHmm).dump
```

```powershell
# 2. prove the path restores, on the disposable load database
.\scripts\restore_drill.ps1
```

Full restore into a real database (destructive — stop API/worker/relay first):

1. `docker exec fin-sm-f-postgres-1 createdb -U postgres smart_file_handler_new`
2. `docker exec fin-sm-f-postgres-1 pg_restore -U postgres -d smart_file_handler_new --no-owner /tmp/sfh.dump`
3. Point `DATABASE_URL` at it, run `uv run alembic upgrade head` (dump may be
   older than the code), start the stack, then:
4. `SELECT count(*) FROM files; SELECT count(*) FROM users;` against the
   expected numbers, and `curl /readyz`.
5. Keep the old database until the new one has served traffic for a day.

Object bytes are **not** in the dump. Enable bucket versioning/lifecycle in
whatever S3-compatible store is used; a metadata-only restore points at keys
that must still exist.

## 5. Migrations and rollback

- Migrations are expand/contract: add nullable columns and new tables first,
  deploy code, drop/rename later. A rollback of code must not require a
  rollback of schema.
- `uv run alembic current` shows the applied revision; `uv run alembic check`
  proves the models match.
- `alembic downgrade -1` is allowed on a disposable database and in CI. In a
  real database, take a dump first; some migrations drop data by design.
- The full round-trip (`downgrade base` → `upgrade head` → `check`) runs in CI
  on every push.

## 6. Secret rotation

| Secret | Effect | Plan |
|---|---|---|
| `SECRET_KEY` | every access and refresh token becomes invalid → all users logged out | planned window; users log in again |
| `OPS_TOKEN` | dashboards/scrapers need the new value | rotate scraper config first |
| DB password | API/worker/relay reconnect on next pool checkout | update env, restart consumers, then `ALTER ROLE` |
| S3 keys | presigned URLs signed with old keys stop working | update env, restart API (signing is local) |

## 7. Before restarting anything, capture

```powershell
curl.exe -s http://127.0.0.1:8000/readyz
curl.exe -s http://127.0.0.1:8000/metrics > backups/metrics-$(Get-Date -Format HHmm).txt
docker compose logs --since 30m api worker relay > backups/logs-$(Get-Date -Format HHmm).txt
docker stats --no-stream
```

A restart destroys the evidence. The outbox and the file state machine make
restarts safe, but "safe" is not "diagnosed".

## 8. Load-test stack

Isolated from the dev stack: database `smart_file_handler_load`, Redis db 1,
bucket `smart-file-handler-load`, API on `:8010`.

```powershell
.\loadtest\run.ps1 up
.\loadtest\run.ps1 smoke
.\loadtest\run.ps1 down      # containers only; the database and volume remain
```

Failure injection against this stack (kills real containers while uploads are in
flight, then checks the database):

```powershell
.\loadtest\chaos.ps1 -Scenario relay     # also: worker | db | redis | s3 | sigterm | all
.\loadtest\chaos.ps1 -Scenario all -Preset s
```

The `db`, `redis` and `s3` scenarios stop the **shared** containers for a few
seconds, so the dev API blips too. Sessions survive — tokens live in the
database, not in a process — and the script restores every container at the
end, including after a failure.
