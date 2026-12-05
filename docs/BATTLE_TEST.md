# Battle test

The phase gates prove that each feature works when nothing goes wrong. This
document is the other half: what happens when a container dies mid-upload, when
the host is offered fifteen times its capacity, when it is held under load for
two hours, when the corpus is ten times bigger, and when the code is restored
from a dump. Every number here was measured on this host; every claim names the script
that produced it, and the raw CSVs stay in `loadtest/results/` (gitignored —
regenerable, and the manifest holds live link tokens).

## 0. What was tested and how

| Area | Script / command | What it proves |
|---|---|---|
| CI gate | `.github/workflows/ci.yml` | lint, types, the suite twice, migration round-trip and both images, on a clean runner |
| Failure injection | `loadtest/chaos.ps1` | nothing is lost or stuck when relay, worker, DB, Redis, S3 or the API itself is killed |
| Stress | `loadtest/run.ps1 stress` + `loadtest/sampler.py` | where the knee is, and that overload is shed, not queued |
| Soak | `loadtest/run.ps1 soak` + `loadtest/sampler.py` | no latency drift, no memory growth, no backlog over 2 h at 200 users |
| Data size | `loadtest/seed.py --preset m` + `size_sweep.py` | the same query mix at 10 000 users / 100 000 files |
| Restore | `scripts/restore_drill.ps1` | a dump actually restores, table for table |
| Supply chain | `uv run --with pip-audit pip-audit` | no known CVEs in the locked dependency set |
| Secrets | `git log -p --all` pattern scan | no credential ever entered the history |

Environment: Windows 11, 16 GB RAM, Docker Desktop (WSL 2), PostgreSQL 16,
Redis 7, SeaweedFS 3.99, `ML_STUB=1`. The dev stack (api :8000, worker, relay,
beat, clamav) stayed up throughout; the load stack (api :8010, two workers,
relay, beat) shares the database server, Redis and object store but uses its own
database (`smart_file_handler_load`), Redis db 1 and bucket.

## 1. The CI gate

The first run on GitHub (`db7977c`) failed at `Test suite (run 1)` after 116 s.
The job log needed repo-admin rights to download, so the only public evidence
was "Process completed with exit code 1" — which is why the workflow now writes
JUnit XML, uploads it as an artifact, and turns each failing test into a
`::error file=...::FAILED ...` annotation. The next red run names the test
without anyone needing admin.

The failure itself was real, and it was a parity bug, not infrastructure:

- `tests/test_files.py::test_init_creates_row_and_presigns` asserted that the
  presigned URL contained `localhost:9000`.
- On this host `.env` sets `S3_PUBLIC_ENDPOINT_URL=http://localhost:9000`, so
  presigning used that host and the assertion passed.
- CI has no `.env` (it must not), so `S3_PUBLIC_ENDPOINT_URL` was empty and the
  presign client fell back to `S3_ENDPOINT_URL=http://127.0.0.1:9000` — a
  different host, a failing assertion, and a suite that was green locally and red
  on the only machine that mattered.

Reproduced by running the suite with the CI environment (`S3_PUBLIC_ENDPOINT_URL`
empty) against a fresh database: same single failure, same test.

Fix, in two parts so the class of bug cannot come back:

1. The test derives the expected host from settings
   (`S3_PUBLIC_ENDPOINT_URL or S3_ENDPOINT_URL`) instead of hard-coding one.
2. `tests/conftest.py` pins `S3_PUBLIC_ENDPOINT_URL` explicitly, so no test can
   silently depend on a developer's `.env`.

Green run `47286371992` on `7dd54e9`: `quality` 5.3 min (lint, types, suite
123 s, suite 117 s, migration round-trip, artifact upload) and `images` 3.0 min
(api 146 s + worker, from `uv.lock` with `--frozen`). Both jobs blocking.

The battle-test commit itself (`6a2701e`, this document included) ran green
again on the same gate: **run `47479010138`**, `quality` 4.1 min (suite 90 s,
then 86 s for the flake-catch run, migration round-trip in 1 s, JUnit artifact
uploaded) and `images` 1.5 min (api 52 s, worker 4 s from the layer cache).

Note for the next person: the same 450 tests take ~40 minutes on this Windows
host and ~2 minutes per run on the 2-core Linux runner. The difference is
Defender scanning plus OneDrive sync on thousands of small temp files, not test
count — do not "fix" a slow local run by adding retries. Every local run used in
this document was the CI environment shape (fresh `smart_file_handler_ci`
database, `S3_PUBLIC_ENDPOINT_URL` empty), so a green local run is comparable to
CI and not just to `.env`.

## 2. Failure injection (`loadtest/chaos.ps1`)

Six scenarios, run in sequence against the load stack with real uploads in
flight. Every scenario ends with an assertion set, and the script restores the
whole stack afterwards even if an assertion failed. Final run: **30 assertions,
0 failures, exit 0**. Raw log: `loadtest/results/chaos-s.log`.

| Scenario | Injected | What the database said |
|---|---|---|
| relay | `docker stop` the outbox publisher, upload 15 files, restart it | 15 rows accumulated unpublished, the files sat in `uploaded` (not lost, not `processing`), then the outbox drained to 0 and all 15 reached a terminal state in 33 s |
| db | `docker restart` PostgreSQL under a live API | `/readyz` green again in **1.1 s** (`pool_pre_ping` discards the dead sockets), a real login succeeds immediately — no stale connection served |
| redis | `docker restart` Redis (broker + rate limiter) | `/readyz` recovers, and the token bucket re-applies: 14 bad logins → 9 × 401 then 5 × 429 |
| s3 | `docker stop` object storage | `/readyz` answers 503 in **2.0 s** naming `s3: down`; an upload fails in **2.1 s** instead of hanging; after restart the probe is green and an upload completes |
| sigterm | `docker stop -t 20` the API | exit code **0** (not 137), `shutdown_complete` logged (engine disposed), no 5xx served before the stop, and the file count is identical before and after (12 633 → 12 633) |
| worker | pause worker-1 the instant a `processing` row appears, `docker kill` it, restart | the task is provably in flight (`rows=1`, still there 2 s later), and after restart all 15 × 4 MiB files reach a terminal state in 23.9 s with `stuck=0` |

**Two real defects this found and that are now fixed** (both shipped, both with
a regression test or a re-measurement):

1. **`/readyz` took 23.5 s to report a dead dependency.** With S3 stopped,
   Docker's userland proxy still accepts the TCP connection and the request
   hangs through three S3 retries (5 s connect + 30 s read each). A readiness
   probe that answers in 23 s is useless to a load balancer — it looks healthy
   for the whole window. Fix: `READINESS_CHECK_TIMEOUT_SECONDS` (default 2.0)
   bounds each of the three checks with `asyncio.wait_for`; live re-measure
   **2.01 s**, and `tests/test_smoke.py::test_readyz_bounds_a_hanging_storage_ping`
   pins it with a storage stub that sleeps 30 s.
2. **The bench crashed instead of reporting.** `worker_throughput.py` polls
   every 5 s while uvicorn closes idle keep-alive sockets after 5 s, so the
   reused socket raced the close (`httpx.RemoteProtocolError`) and the whole
   measurement died. Fix: retry on `httpx.TransportError` for that poll only —
   a dropped connection is not a stuck file. The bench also grew `--size` (KiB)
   because 8 KiB files finish in well under a second, which made "kill the
   worker mid-task" untestable.

Two harness bugs were also fixed rather than worked around: the stuck-row
query used `files.updated_at`, which does not exist (the sweeper ages rows by
`created_at`), and `docker kill` on a *paused* container was verified to work
(Docker thaws it to deliver SIGKILL) before the worker scenario relied on it.

One topology note: the load stack originally ran api + two workers + relay, and
the soak run below exposed why that is not production-shaped — nothing was
sweeping. `run.ps1 up` now also starts **beat**, so the soak exercises the
stuck-row/expiry sweeper rather than a stack in which nothing is ever
reclaimed. The chaos worker scenario never depended on it: the redelivery that
took those 15 files to a terminal state came from `reject_on_worker_lost` and
the broker visibility timeout, not from a 10-minute stuck-row rescue, which is
why it completes in 23.9 s.

## 3. Stress: where the knee is

`loadtest/run.ps1 stress` steps +200 users every 2 min to 1 200. One API
process, the full persona mix, sampled every 60 s by `loadtest/sampler.py`
(server-side numbers, so client timeouts cannot hide in them).

Run: **71 537 requests in 724 s**, 36 382 client-visible failures (50.86 %) —
of which **34 616 are the deliberate `503 server_busy`** and only ~1 766 (2.5 %
of all requests) are 10 s client timeouts. Zero 500s. Peak in-flight exactly
64 = `MAX_IN_FLIGHT_REQUESTS`, so the admission gate was the binding constraint
the whole time.

| Users | Offered req/s | Admitted req/s | Shed | Admitted p95 |
|---:|---:|---:|---:|---:|
| 200 | 62 | **51** | 19 % | 2.29 s |
| 400 | 110 | 41 | 63 % | 2.39 s |
| 600 | 90 | 35 | 61 % | 2.38 s |
| 800 | 79 | 32 | 60 % | 2.27 s |
| 1 000 | 78 | 44 | 44 % | 2.17 s |
| 1 200 (partial) | 53 | 40 | 24 % | 2.42 s |

Read it carefully, because the interesting part is what the table *cannot*
show: **the offered rate stops climbing at 400 users**. This is a closed-loop
generator on the same 16 GB host — once a virtual user waits 30-60 s for a
response it cannot offer more load, so rows above 400 measure Locust, not the
API. The server-side histogram makes the same point from the other side: the
interval p95 of **admitted** requests never exceeds **2.42 s** in the whole
run, while the client's cumulative p95 is 39 s — the 39 s is
time spent queued behind 35 000 instant 503s, not service time.

So the capacity statement is conservative and simple: **one process saturates
at ~50 admitted req/s and the knee is at ~200 concurrently active users** (at
200 it already sheds 19 %). Beyond that, adding users adds refusals, not
throughput, and the latencies of the requests that are admitted do not
degrade — which is exactly the shape admission control is supposed to produce.

The 18-27 % failure rates on the mutating endpoints that look alarming in the
Locust table (`POST /folders/{id}/grants` 54 %, `DELETE /links/{id}` 27 %) are
the same 503s: these endpoints are rare enough that almost every sample lands
during saturation. The `409 grant_exists` rows in the error report are the
sharer persona retrying its own duplicate grant, not an API fault.

## 4. Soak: two hours at the knee

`loadtest/run.ps1 soak` holds **200 users** (160 browser, 30 uploader, 10 sharer)
for two hours against preset S, with the full topology — api, two workers, relay
**and beat** — and `loadtest/sampler.py` taking a server-side sample every 60 s.
200 is deliberately the knee from §3: the point is not to find the limit (that
was §3) but to sit on it for 120 minutes and watch for drift.

Run: **267 472 client requests, 37.2 req/s offered, 174 578 admitted by the API**
(`sfh_http_requests_total` 34 621 → 209 199). Failures 85 281 (31.9 %), and every
one of them is accounted for:

| Client-visible failure | Count | Share | What it is |
|---|---:|---:|---|
| `503 server_busy` | 79 488 | 29.7 % | admission control doing its job — the server's own shed counter moved by 79 480 over the same window, so client and server agree to within 8 requests |
| no response at all (`status 0`) | 3 587 | 1.3 % | keep-alive reuse raced uvicorn's 5 s idle close; the same class of race that broke the throughput bench (§2), here absorbed by Locust's retry |
| `409 grant_exists` | 1 668 | 0.6 % | the sharer persona retrying its own duplicate grant |
| `503` raised as an HTTP error by the harness | 496 | 0.2 % | same shed, on the `DELETE` endpoints |
| transport errors | 42 | 0.02 % | 33 `RemoteDisconnected`, 5 client timeouts, 4 connection resets — all keep-alive races of the same class |
| **`500`** | **0** | **0 %** | — |

Server-side, sampled every minute (20-minute buckets; the last five minutes are
the shape winding down and are dropped):

| t (min) | req/s | shed % | p95 (s) | pool timeouts | outbox | queue | pending | done/min | api mem (MB) | workers (MB) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | 31.2 | 39.4 | 4.67 | 68 | 5 | 54 | 1 172 | 53.4 | 139 | 933 |
| 20 | 20.3 | 38.8 | 4.89 | 160 | 10 | 9 | 1 024 | 22.8 | 142 | 936 |
| 41 | 22.2 | 21.7 | 4.55 | 81 | 6 | 10 | 1 047 | 59.6 | 142 | 946 |
| 61 | 23.0 | 21.3 | 4.61 | 160 | 6 | 17 | 424 | 59.6 | 140 | 943 |
| 81 | 23.9 | 31.9 | 7.89 | 27 | 8 | 15 | 854 | 36.9 | 139 | 944 |
| 101 | 22.2 | 27.3 | 2.26 | 2 | 12 | 15 | 1 241 | 39.1 | 138 | 944 |

Against the pass criteria this pass set for itself:

| Criterion | Result |
|---|---|
| **No 5xx other than the deliberate `503`** | **pass** — zero `500`s in 267 472 requests |
| **No latency drift** | **pass** — admitted interval p95: first half median **2.39 s**, second half **2.17 s**, single-interval max 7.89 s. The *client's* p95 is 6.5 s (p50 1.7 s, p99 18 s) and that gap is structural: the server histogram starts inside the app, so it cannot see the OS accept queue, uvicorn's dispatch loop or the co-resident generator's own event loop, and presigned PUT/GET bytes (p95 660 ms) never touch the API at all |
| **No memory growth** | **pass** — API 136–152 MB across two hours (mean 142 → 138), workers 925–951 MB for both processes (mean 939 → 943), beat flat at 224 MB. The one outlier, 203.1 MB at t=30 min, was gone by the next sample and never returned |
| **No backlog growth** | **pass** — outbox never above **12** rows, Celery queue **0** for the whole steady state (the 54 is the ramp), and the pipeline queue (`uploaded` + `processing`) peaked at 57 in the first three minutes (ramp, plus the stress run's leftovers) and never exceeded **19** after that — about 25 seconds of work for two workers |
| **Pipeline keeps up** | **pass** — 5 843 files reached `done` during the run (48.7/min), **0 failed, 0 quarantined**, and every file that was initiated eventually reached a terminal state |

Three things this run taught us that the stress run could not:

1. **Backpressure surfaces as `pending_upload`, and the sweeper handles it.**
   When `complete` is shed, the init already reserved quota, so the row sits in
   `pending_upload` until `upload_expires_at`. That count parked at ~1 000 (≈ 15
   minutes of abandoned inits at ~1.1/s) and the expiry sweep kept the *oldest
   expired* row under 70 s past its expiry — i.e. the reaper is not losing a race
   against the workload. This is also the query documented as unbounded in
   `docs/SCALING.md`; at ~30 rows per pass it is unambiguous noise.
2. **The DB pool is a second, much narrower gate than admission control.** 504
   pool timeouts in two hours (0.07/s) is small, but it explains the connection
   churn: with `DB_POOL_SIZE=10` + `DB_POOL_MAX_OVERFLOW=20` against
   `MAX_IN_FLIGHT_REQUESTS=64`, most of the 30 slots in use are *overflow*
   connections, and QueuePool closes an overflow connection on checkin whenever
   the core pool is already full. Under a closed loop the API therefore opened
   **~9.4 new database connections per second** (measured: `pg_stat_database.sessions`
   +94 in 10 s) and paid the per-connection type introspection every time
   (`typeinfo_tree`: 63 401 calls, one per connection). It is not a leak —
   `pg_stat_activity` stayed at 11–30 backends and memory was flat — but the
   honest sizing rule is `MAX_IN_FLIGHT_REQUESTS ≤ pool_size + max_overflow`,
   or a bigger pool. Left as-is for now: it costs a few percent of DB CPU.
3. **The offered rate falls when the service slows, so "req/s" is not a fixed
   input.** First half: 24.7 admitted req/s at 33.8 % shed; second half: 22.5 at
   27.7 %. Offered load dropped by the same arithmetic because a closed-loop
   generator cannot offer more while its users are waiting. Capacity claims have
   to be phrased as "~25 admitted req/s at 200 active users", never as a
   throughput number in isolation.

## 5. Data size: preset M

Everything above ran on preset **S** (1 000 users, 10 000 files). Ten times the
corpus is the next question: does any query shape change class when the tables
grow? `seed.py --preset m` rebuilds the disposable database with **10 000 users,
100 000 files, 40 000 folders, 20 000 labels, 9 999 grants and 200 public
links** in 1.0 min; `size_sweep.py` then runs the same three read endpoints the
API is built around, 80 sequential requests each, against a freshly seeded
database for each preset so neither side benefits from a warm cache:

| Preset | Endpoint | p50 (ms) | p95 (ms) | p99 (ms) | max (ms) |
|---|---|---:|---:|---:|---:|
| S (10k files) | `GET /files` | 38.6 | 100.1 | 184.9 | 187.4 |
| S | `GET /search` | 34.6 | 112.8 | 201.6 | 214.5 |
| S | `GET /shared-with-me` | 24.4 | 80.0 | 92.6 | 186.8 |
| **M (100k files)** | `GET /files` | **45.3** | **146.7** | **247.8** | **404.9** |
| M | `GET /search` | **87.7** | **201.2** | **220.9** | **310.7** |
| M | `GET /shared-with-me` | **37.9** | **121.6** | **168.8** | **190.6** |

Ten times the rows costs **1.2–2.5× the latency at p95**, not 10× — the queries
are index seeks and the plans do not change class (`docs/SCALING.md`, and the
EXPLAIN evidence in `docs/adr/0002-search.md`). At 100 000 files the slowest
p99 is still 248 ms. Storage went from ~15 MB of heap to **101 MB for `files`
+ 49 MB of its indexes**, which is also what the restore dump grew to (§6).

Search grows the most (+154 % at p50) because `ts_rank_cd` and the trigram
similarity have to touch a larger posting list even though the actor sees only
their own rows — the per-user scope is applied after ranking.

Two honest limits on this table: it is **sequential** (80 requests, no
concurrency), so it measures query time, not throughput; and every seeded user
owns the same 10 files, so the corpus grew while the *working set per user* did
not. A single user with 100 000 files of their own exercises different plans
(folder listing and keyset pagination over one huge folder) and has not been
measured — that is the case `docs/SCALING.md` sizes for, not this one.

## 6. Restore drill

`scripts/restore_drill.ps1` dumps the load database with `pg_dump -Fc`, restores
it into a scratch database, compares per-table row counts, then drops the
scratch. The source database is never written to. It ran against **preset M** —
10 000 users, 100 000 files, 40 160 folders, 20 000 labels, 10 008 permissions,
200 public links — i.e. ten times the corpus of the Phase 13 drill:

```
dump written: backups/restore_drill.dump (14.16 MB)
tables=12 rows=184020 mismatches=0
scratch 'sfh_restore_drill' dropped
RESTORE DRILL PASSED
```

12 tables, 184 020 rows, every count identical. The rails that make it safe to
run on a developer machine are part of the script: the source name must end in
`_load` (pointing it at the dev database is a decision, not an accident), the
scratch name is fixed, an existing scratch is refused rather than overwritten,
and the scratch is dropped on the way out.

What this does **not** prove, stated plainly:

- **Objects are not in the dump.** Evidence bytes live in object storage, so a
  database restore alone brings back the metadata plane; the bucket needs its
  own backup (the store is a single SeaweedFS volume here, and `docs/RUNBOOK.md`
  §4 describes both halves). A file restored without its object fails
  deterministically — `storage: object missing`, retried and then `failed` —
  not silently.
- **No point-in-time recovery.** There is no WAL archiving or replica; the
  stated RPO is the age of the last dump. Continuity, scheduling and shipping
  dumps off-host are deployment work, which is out of scope by decision.
- **Same server, same version.** The restore ran into the same PostgreSQL 16
  instance. Cross-version restores (`pg_dump` from 16 into 17) are supported by
  the format but untested here.

## 7. Supply chain and secrets

**Dependencies.** `uv run --with pip-audit pip-audit` audits the exact locked
environment (182 packages, the same set `uv sync --frozen` installs): **no known
vulnerabilities**. No dependency was added for this phase; `pip-audit` itself ran
transiently via `uv run --with` and is not in `pyproject.toml`.

**Secrets.** A scan of the whole history (`git log -p --all`, 37 commits,
66 090 diff lines) for AWS keys, private-key headers, GitHub/Slack/OpenAI/Google
tokens and JWTs found **zero** matches. `.env` has never been committed — only
`.env.example`, whose `SECRET_KEY` is the literal placeholder. The only
password-shaped literals in the history are test fixtures
(`correct-horse-1`, `battle-test-pass-1`, …) and the load-test account password,
which exists only in the gitignored manifest.

## 8. What this does not cover

- **Deployment.** VPS, TLS, a public URL and a production compose file are out
  of scope by decision; there is no `deploy.yml`.
- **Real ML under load.** Every run here used `ML_STUB=1`. The real CLIP/PyMuPDF
  path was validated once, standalone (see the Phase 7 checkpoint), because a
  ~1.5 GB model cannot co-run with the full stack plus Locust on 16 GB.
- **Preset L** (50 000 users / 1 000 000 files, ~40 min seed, ~3 GB) — not run;
  M is the largest tier this host can hold alongside everything else. The
  extrapolation to L/1M is in `docs/SCALING.md` and is labelled as extrapolation.
- **Multi-node behaviour.** One API process is measured; the horizontal story
  (stateless replicas, shared nothing but PG/Redis/S3) is argued from that, not
  measured on a cluster.
- **Browser UI under load.** `web/` is frozen and was not part of this pass.
- **Alerts were validated, not fired.** `deploy/observability/rules/sfh-alerts.yml`
  encodes the nine thresholds from `docs/RUNBOOK.md` §2 and passes
  `promtool check rules`, but no Alertmanager ships with the overlay, so the
  routing half is a deployment decision. The chaos runs did produce the
  conditions several of these rules test for (relay process stopped, worker
  SIGKILLed), but Prometheus is not part of the load stack and was not running
  during them, so no rule has yet been evaluated against a real outage.

## 9. Reproducing this pass

The whole sequence is serial on purpose: the suite, the load stack and the
seeder all use PostgreSQL, and the pytest fixture holds the pipeline-pause
advisory lock for the duration of every test, so anything that needs the relay
to publish must not overlap with a test run.

```powershell
# 0. stack + load stack (two workers and beat, like the dev topology)
docker compose up -d
.\loadtest\run.ps1 seed -Preset s
.\loadtest\run.ps1 up -Workers 2

# 1. failure injection, ~12 min
.\loadtest\chaos.ps1 -Scenario all -Preset s -Files 15

# 2. stress to the knee, 12 min + sampler
uv run python loadtest/sampler.py --minutes 22 --out loadtest/results/stress-samples.csv
.\loadtest\run.ps1 stress -Preset s
uv run python loadtest/summarize.py loadtest/results/stress-samples.csv --bucket 120

# 3. soak, 2 h
uv run python loadtest/sampler.py --minutes 125 --out loadtest/results/soak-samples.csv
.\loadtest\run.ps1 soak -Preset s
uv run python loadtest/summarize.py loadtest/results/soak-samples.csv --bucket 600

# 4. ten times the data, then the restore drill, then the S side of the
#    comparison (one script, two dataset sizes)
.\loadtest\run.ps1 down
.\loadtest\run.ps1 seed -Preset m
.\loadtest\run.ps1 up -Workers 2
.\loadtest\run.ps1 sweep -Preset m
.\scripts\restore_drill.ps1
.\loadtest\run.ps1 down
.\loadtest\run.ps1 seed -Preset s
.\loadtest\run.ps1 up -Workers 2
.\loadtest\run.ps1 sweep -Preset s

# 5. supply chain
uv run --with pip-audit pip-audit
```

`stress` and `soak` exit 1 by design (Locust's default is to fail the process
when any request failed, and both runs are *supposed* to produce 503s). The pass
criterion is not the exit code but the sampler: admitted p95 bounded, shedding
reported, no 5xx, no backlog growth.


## 10. Readiness scorecard

The question this pass was asked to answer: how ready is this backend, out of
100? The rubric is weighted toward the things a bug report cannot tell you —
the specification, the failure paths, the security posture, the capacity
statement — and it deliberately excludes deployment, because that half was
scoped out by decision.

| Area | Score | Max | Evidence | What is missing for full marks |
|---|---:|---:|---|---|
| Specification | 20 | 20 | 13 phases, all checkpoints met except the deploy half | — (scope agreed) |
| Tests | 14 | 15 | 450 tests, authz matrix, concurrency races, migrations round-trip, the suite twice in CI | no browser/E2E suite in CI; frontend untested |
| Failure handling | 13 | 15 | six chaos scenarios, 30 assertions, 0 failures; graceful shutdown; redelivery proven | no network partition, no disk-full exercise, no multi-node failover |
| Security | 12.5 | 14 | threat model, argon2, token families, rate limits, OPS_TOKEN, CSP/headers, secret scan, no CVEs | no external pentest; shared-link email enumeration is a documented trade-off; no TLS/WAF (deployment) |
| Performance | 6.5 | 9 | knee measured, shedding proven, 2 h soak flat, 10x data sweep | one process on one host with the generator co-resident; horizontal scaling argued, not measured; pool/cap mismatch (4.2) left in |
| Operations | 9.5 | 10 | runbook with thresholds, 14-panel dashboard, 9 validated alert rules, bounded readiness probes | no Alertmanager routing; no scheduled backup job (deployment) |
| Supply chain | 6.5 | 7 | pip-audit clean (182 pkgs), every licence recorded, MIT project licence | images pinned by tag, not by digest |
| Data safety | 6 | 6 | restore proven at 184 020 rows / 0 mismatches, expand-contract documented, explicit ON DELETE everywhere, quota invariants tested | — |
| Frontend | 3 | 4 | the API is complete for every screen; breaking changes documented per phase | the post-freeze UI alignment pass has not run |
| **Total** | **91** | **100** | | |

How to read it:

- **91 is the number for the agreed scope.** If deployment (VPS, TLS, a public
  URL, Alertmanager routing, an off-host dump schedule) were counted, the same
  work is roughly **76/100** — those are four large, unstarted areas, not
  polish.
- The missing points are **specific and known**, not "unknown unknowns": each
  row names what would earn it. Two are cheap (pin images by digest, run the UI
  alignment pass); three are expensive (multi-node measurement, external
  pentest, deployment).
- The weakest area relative to its weight is **performance**, and that is a
  measurement limitation, not a defect: the capacity claim (~50 req/s per
  process, knee at ~200 concurrent users) is honest about being from one box.

