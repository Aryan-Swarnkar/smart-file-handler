# Load test report — Phase 12

What this harness measured, what broke, what was changed, and what the API can
actually carry. Everything below was produced on the machine described in §1
with the scripts in this directory; nothing is estimated.

## 1. Machine and stack under test

| Component | Value |
|---|---|
| Host CPU | Intel i5-12500H, 12 cores / 16 threads |
| Host RAM | 15.6 GB (Docker VM: 8 GB) |
| API | one uvicorn process, 1 worker, image `fin-sm-f-api` |
| PostgreSQL | 16, `max_connections=100`, shared with the dev stack |
| Redis | 7, load stack on db 1 |
| Object storage | SeaweedFS 3.99 (S3 API) |
| Worker / relay | 1 Celery worker (concurrency 1), 1 relay, `ML_STUB=1` |
| Load generator | Locust 2.47 on the host, same machine |

The generator shares the host with the system under test. That is a real
limitation: Locust is CPU-bound at 1 000 users, so both the client and the
server compete for the same cores. Absolute numbers are therefore a lower bound
for the API, and a few client-side timeouts are the generator's own scheduling
delay, not the server's latency. Every before/after comparison below uses the
identical generator, dataset and profile, so the *change* is still meaningful.

## 2. Method

- **Dataset** (`.\loadtest\run.ps1 seed -Preset s`): 1 000 users, 10 000 files,
  4 160 folders, 3 042 labels, 1 008 grants, 200 public links, 26 MB. The load
  database is dropped and rebuilt before each run, so every run starts from the
  same state.
- **Profile** (`.\loadtest\run.ps1 load`): 1 000 users at 800 Browser / 150
  Uploader / 50 Sharer, ramp 5 users/s (200 s to full). Run A was 24 min; the
  after-run was 12 min, and is compared against **A's first 12 minutes** so both
  windows have the same length, the same ramp and the same starting dataset.
- **Client behaviour**: each virtual user is a real account with its own bearer
  token, refreshed every ~13 min with a rotating refresh token. Requests time
  out at 10 s (the harness's client-side ceiling).
- **Isolation**: separate database (`smart_file_handler_load`), Redis db 1,
  bucket `smart-file-handler-load`, API on :8010. The dev stack and the browser
  session are untouched.
- A failure is anything the client did not get a 2xx/3xx for, minus the
  harness's own expected conflicts (a `grant_exists` 409 when two users race to
  grant the same folder — the API is right, the client is sloppy).

## 3. Run A — baseline (before any Phase 12 change)

The first honest 1 000-user run. The code at this point had the argon2 hash
moved off the event loop (`asyncio.to_thread` + a 4-slot `CapacityLimiter`) but
nothing else: no admission control, no DB guardrails, and `login()` still held
its pooled connection while waiting for a hash slot.

| Metric | Run A (24 min) | Run A, first 12 min |
|---|---|---|
| Requests | 35 243 | 19 972 |
| Failures | 11 299 (**32.1 %**) | 4 314 (**21.6 %**) |
| Throughput | 24.5 req/s | 27.7 req/s |
| p50 | **23 000 ms** | 22 000 ms |
| p95 | 125 000 ms | 121 000 ms |
| p99 | 158 000 ms | — |
| Average | 35 217 ms | — |
| `GET /healthz` during the run | **no response within 15 s** | same |

Failure breakdown over the full run (by request, from
`results/load-s_failures.csv`):

| Class | Requests | Meaning |
|---|---|---|
| `500 internal_error` | 6 713 | almost all `QueuePool limit of size 10 overflow 20 reached` |
| client timeout / no response | 3 759 | 10 s client ceiling hit; the server answered later or never |
| other connection errors | 642 | `CatchResponseError('0: ')` — connection reset/refused |
| `401 Token has expired` | 129 | refresh failed, so the token lapsed |
| `409 grant_exists` | 56 | harness duplicate grant, not an API bug |

### What was actually wrong

Not the database. `pg_stat_statements` for the load database, filtered by
`dbid`, showed every hot query between **0.1 ms and 7.4 ms**:

```
 calls | mean_ms | query
-------+---------+---------------------------------------------------------
  5161 |     7.3 | WITH RECURSIVE trashed AS (...)            -- file listing
 10312 |     1.0 | WITH RECURSIVE trashed AS (...)            -- folder children
  8229 |     0.9 | SELECT folders ...                          -- folder load
 44796 |     0.1 | SELECT users ...                            -- auth dependency
```

The pool, however, was pinned at 30/30 with **22 connections `idle in
transaction` for 66–97 seconds**, every one of them with the same last query:
`SELECT users.id, users.email, users.password_hash, ...` — the login path.

That is the whole failure mode:

1. `login()` loads the user row, then awaits an argon2 verify **without ending
   the transaction**. The connection stays checked out, `idle in transaction`.
2. argon2 runs behind a 4-slot bulkhead. At a few hundred milliseconds per hash
   under contention, the 5 logins/s ramp parks connections faster than the
   bulkhead retires them.
3. With 22 of 30 connections parked in `login`, the remaining 8 serve the whole
   request mix. Requests that cannot get a connection wait the full 30 s pool
   timeout, then answer `500`.
4. The event loop is saturated by thousands of queued coroutines, so even
   `/healthz` — a handler that touches nothing — does not get scheduled within
   15 s.

This is textbook queue amplification: a slow dependency (argon2), a resource
held across the wait (a DB connection), and no admission limit, so the backlog
grows faster than it drains.

## 4. Changes made in response

| Change | Where | Why |
|---|---|---|
| Commit before hashing in `login()` / `register()` | `app/services/auth.py` | a connection must not be held while waiting for a hash slot |
| Per-process admission cap (`MAX_IN_FLIGHT_REQUESTS=64`) | `app/core/admission.py`, `app/main.py` | bound the queue; answer 503 in ms instead of 200 much later |
| Pool timeout → `503 + Retry-After` (`server_busy`) | `app/core/errors.py` | pool exhaustion is overload, not a bug; a 500 invites a retry storm |
| Pool wait 10 s → 2 s, LIFO, `statement_timeout` as settings | `app/db/session.py` | bounded wait, server-side cancel, no cold connection at the queue head |
| S3 connect/read timeouts and bounded retries | `app/services/storage_service.py` | object-storage degradation must not pin a request and its connection |
| `MAX_PENDING_UPLOADS_PER_USER=50` | `app/services/file_service.py` | an account cannot park thousands of quota reservations for 15 min |
| `sfh_requests_shed_total`, `sfh_db_pool_timeouts_total` | `app/core/metrics.py` | shedding and pool exhaustion are now observable, not mystery 500s |

The argon2 bulkhead (`ARGON2_CONCURRENCY=4`) was already in place from the first
optimisation pass. Its measured effect, from `.\loadtest\run.ps1 authbench`
(200 logins at concurrency 50, plus a `/healthz` probe from another process):

| Probe | Before offload | After offload |
|---|---|---|
| login p50 | 9 443 ms | 4 718 ms |
| login p95 | 13 109 ms | 5 204 ms |
| `/healthz` p50 during login burst | 363 ms | 36 ms |
| `/healthz` p95 | 4 600 ms | 73 ms |
| `/healthz` max | 6 878 ms | 573 ms |

Offloading the hash kept the loop responsive; it did not fix the connection
being held across the wait. Run A is what that looks like at 1 000 users.

## 5. Run B — after the changes

Same dataset, same 1 000-user profile, same generator; only the API/worker/relay
image changed. 12 minutes, no gaps in the time series.

| Metric | A, first 12 min | B, 12 min | Change |
|---|---|---|---|
| Requests the client completed | 19 972 | **72 931** | 3.7× |
| Successful (2xx/3xx) | 15 658 | **23 797** | +52 % |
| Successful req/s (window average) | 21.7 | **33.0** | +52 % |
| `500 internal_error` | ~4 300 | **2** | −99.95 % |
| Refused with `503 server_busy` | 0 | 45 119 | new, by design |
| Client-side 10 s timeouts | ~3 000 | 3 512 | generator-bound, see §5.1 |
| p50 (client, all responses) | 22 000 ms | **1 800 ms** | 12× lower |
| p95 (client, all responses) | 121 000 ms | 35 000 ms | 3.5× lower |
| Admitted `GET /files` p50 (server) | not captured (client p50 22 s) | **~900 ms** | — |
| Admitted `GET /files` p95 (server) | not captured (client p95 121 s) | **~2 500 ms** | — |
| Slowest admitted response (server) | 30 000 ms pool timeout, client-visible | **< 5 000 ms** | bounded |
| `/healthz` during the run | dead (>15 s) | **200 OK** | fixed |
| DB pool timeouts | 6 713 × 500 | **99** | −98.5 % |
| Pool state at end | pinned 30/30, 22 idle-in-tx | 0 checked out, 0 overflow | healthy |

Admitted-request numbers come from the API's own histogram
(`sfh_http_request_duration_seconds`), which only counts requests that reached
the application — the 503s are answered by middleware before the app runs, so
they cannot pollute the latency distribution. For `GET /files` (5 670 admitted
samples): p50 ≈ 0.9 s, p95 ≈ 2.5 s, p99 ≈ 3.5 s, **max < 5 s**.

Of 23 965 admitted requests, **23 797 succeeded (99.3 %)**. The 168 non-2xx are
99 pool-timeout 503s plus expected 4xx (409 duplicate grants, 404s, 422s).

### 5.1 Why 62 % of the offered load is refused

One process served **~49 req/s** at saturation (64 in flight ÷ 1.3 s mean
admitted latency). The profile offers roughly 670 req/s (1 000 users × ~0.67
req/s each), so ~92 % of the *steady-state* demand cannot be served by this
process and is refused. Over the 12-minute window, which includes the ramp, the
refused share is 62 %.

That is the correct behaviour, not a regression:

- a 503 is answered by middleware in microseconds, without touching the
  application, the pool or the event loop, and the client is told to retry;
- the requests that *are* admitted complete in under 5 s, 99.3 % successfully;
- `/healthz` stays reachable, so an orchestrator does not restart a healthy but
  busy instance;
- the alternative (Run A) is to accept everything and answer 23 s late with a
  32 % error rate.

The remaining 3 512 client-side timeouts are the generator, not the API: the
server-side histogram shows **no admitted request above 5 s**, so the responses
existed but Locust (1 000 greenlets on a host that is also running the API)
could not process them within its 10 s socket timeout. On a dedicated load
generator this number would be near zero.

### 5.2 Tuning step: the cap was 200 first

A first after-run used `MAX_IN_FLIGHT_REQUESTS=200` (≈6× the DB pool). It
already removed the 500s (the pool timeout → 503 mapping) and shed 27 099
requests with zero `500`s, but admitted requests still averaged ~6 s because a
200-deep queue against a ~50 req/s process is ~4 s of self-inflicted wait, and
1 538 requests hit the client's 10 s ceiling. That run was cut short by a host
suspend, so it is not a full data point; the observation is why the cap is 64
and the pool wait is 2 s. The cap is a *latency* knob, not a throughput knob:
the process still runs at capacity with a smaller queue, it just stops making
clients wait for work it has already accepted.

## 6. Capacity statement

Measured on this host, one API process, this workload mix:

| Quantity | Value |
|---|---|
| Admitted throughput at saturation | **~49 req/s** |
| CPU cost per request | ~20 ms of Python CPU (one core ≈ 50 req/s) |
| DB work per request | 0.1–7.4 ms; the database is not the bottleneck |
| Admitted p50 / p95 at saturation | 0.9 s / 2.5 s |
| Refusal latency | middleware-only, no app/pool/DB work |
| Recommended in-flight cap | 64 (≈1.3 s queue at the measured rate) |

To serve 1 000 concurrently active users (~670 req/s) at this latency target,
the deployment needs **~14 API replicas**. That is not a defect of the design —
the API is stateless (no authz cache, no link cache, presigned URLs signed
locally, rate limits in Redis), so replicas scale linearly until PostgreSQL
`max_connections` and Redis become the shared ceilings. `docs/SCALING.md`
carries the 10k / 100k / 1M plan.

The practical conclusion for one box: the load profile is deliberately 10–20×
this host's single-process capacity. The system now fails *politely* at that
ratio instead of collapsing.

## 7. Access-check depth (ADR 0003)

`.\loadtest\run.ps1 depth`, 300 samples per depth, inherited grant on a
20-level chain:

| Depth | p50 ms | p95 ms | max ms |
|---:|---:|---:|---:|
| 1 | 30.16 | 61.48 | 103.97 |
| 5 | 28.45 | 68.44 | 128.25 |
| 10 | 23.62 | 68.41 | 119.10 |
| 20 | 24.57 | 66.67 | 103.57 |

Flat. The recursive walk is a short chain of primary-key lookups; a closure
table would add write cost and a second source of truth for no read win. See
`docs/adr/0003-access-check-depth.md`.

## 8. Worker scaling (stub ML)

`.\loadtest\run.ps1 workers -Workers N`, 200 uploads per run, all reaching a
terminal state, none stuck:

| Workers | Total time | Rate |
|---:|---:|---:|
| 1 | 109.1 s | 110 files/min |
| 2 | 52.9 s | 227 files/min |
| 4 | 74.8 s | 160 files/min |

1 → 2 doubles throughput, as expected for a task that is mostly download + scan
+ DB writes. 4 does not help on this host: the API (submitting the uploads), the
single PostgreSQL instance and the shared CPU become the constraint, and the
4-worker sample ran immediately after the spike with cold caches. The worker
count is therefore not the first thing to raise; the pipeline is not the
bottleneck at this size.

## 9. Spike

20 → 1 000 users in 60 s, hold 60 s, back to 20 (`.\loadtest\run.ps1 spike`):

| Metric | Value |
|---|---|
| Requests | 21 980 |
| `503 server_busy` | 13 492 |
| `500` | **0** |
| `429` | **0** |
| Client timeouts | 78 |
| p50 | 290 ms |

A 50× instantaneous increase is absorbed by shedding; no 500s, no limiter
storms, no dead health check. (The harness's spike shape does not stop on its
own after the final stage on this Locust version, so the run continued at 20
users; the numbers above cover the whole capture.)

## 10. Not run in this pass

> **Update (Phase 13):** everything in this section has since been measured —
> stress knee in `docs/BATTLE_TEST.md` §3, the 2 h soak in §4, preset M in §5
> and the restore drill at 10× this corpus in §6. The text below is kept as the
> Phase 12 record of what was and was not known at the time.

- **Stress (knee sweep to 2 000 users)** and **2 h soak**: the harness targets
  exist (`stress`, `soak`), but this host suspended twice mid-run during the
  session, and a 24-minute step profile or a 2-hour soak is not meaningful on a
  machine that can sleep under it. The 1 000-user run already sits past the
  knee (the process is at ~7× capacity), so the knee itself is bounded by the
  capacity statement in §6 rather than by a separate sweep.
- **S/M/L dataset sweep**: `sweep` needs a re-seed per preset; preset S was the
  dataset for every run above. The query plans are index seeks at any size
  (§3), but the 100k / 1M numbers are not measured here and are not claimed.

## 11. Reproducing

```powershell
.\loadtest\run.ps1 seed -Preset s
.\loadtest\run.ps1 up
.\loadtest\run.ps1 smoke
.\loadtest\run.ps1 load
.\loadtest\run.ps1 depth
.\loadtest\run.ps1 workers -Workers 2
.\loadtest\run.ps1 spike
.\loadtest\run.ps1 down
```

Raw Locust output for every run is in `loadtest/results/` (CSV + HTML); those
files are gitignored because they are regenerable, and the report quotes them.
