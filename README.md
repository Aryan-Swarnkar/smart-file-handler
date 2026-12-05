# smart-file-handler

[![CI](https://github.com/Aryan-Swarnkar/smart-file-handler/actions/workflows/ci.yml/badge.svg)](https://github.com/Aryan-Swarnkar/smart-file-handler/actions/workflows/ci.yml)

Async, Drive-style file backend: folders with inherited permissions, sharing by
grant and public link, quotas, and an outbox-driven scan/label pipeline. FastAPI
+ PostgreSQL 16 + Redis + Celery + S3-compatible object storage.

The repository also contains the React frontend in `web/`, but the backend is the
product: the UI is a client of the same public API.

## What it does

- **Folders** — adjacency list with a depth cap of 20, inherited permissions
  resolved per request. Access is decided by `AccessService`; a caller without
  access gets `404`, never `403`, so ids cannot be probed.
- **Uploads** — `POST /files/init` reserves quota atomically and returns a
  presigned PUT; bytes never pass through the API. `Idempotency-Key` makes
  retries safe. Abandoned uploads are reaped after a TTL, and an account can
  hold only a bounded number of unfinished uploads.
- **Pipelines** — completing an upload writes an outbox row in the same
  transaction. A relay publishes it to Celery; a conditional state machine
  (`uploaded → processing → done|failed|quarantined`) makes duplicate
  deliveries no-ops. ClamAV scans every file, images get CLIP labels, PDFs get
  extracted text and a topic. `ML_STUB=1` (the default) swaps real models for
  deterministic fakes.
- **Search** — PostgreSQL full-text (`tsvector`) plus trigram fuzzy matching,
  scoped to owned files, direct grants and granted folder subtrees.
- **Sharing** — per-user grants and public links (hashed token at rest, optional
  password and expiry, download allowed/denied).
- **Trash and purge** — soft delete with a retention window, asynchronous
  batched purge, quota released exactly once.
- **Audit** — append-only `audit_log`, written in the same transaction as the
  change it describes.
- **Operations** — Prometheus metrics on the API, relay and worker, opt-in
  OpenTelemetry tracing that follows the outbox across processes, structured
  JSON logs with request ids, `/healthz` and `/readyz`.

## Architecture in one picture

```
client ──► API (FastAPI) ──► PostgreSQL
  │            │  └────────► Redis (rate limits)
  │            └── presigned PUT/GET ──► S3-compatible storage
  │
  └── object bytes never touch the API

API tx ──► outbox row ──► relay (single publisher) ──► Celery ──► worker
                                                          ├─ ClamAV scan
                                                          ├─ image labels
                                                          ├─ PDF text/topic
                                                          └─ purge / delete_object
```

Hard rules the code follows (see `AGENTS.md`):

1. routers → services → repositories; SQL only in `app/repositories/`
2. every service takes an explicit actor and resolves access first
3. the outbox is the only bridge from DB state to Celery — the API never
   enqueues directly
4. keyset pagination everywhere, no `OFFSET`
5. no authz or link-validity caches: revocation applies on the next request
6. no blocking calls on the event loop; workers own their engine (`NullPool`)

## Quick start (local, Docker)

Requirements: Docker Desktop with Compose, Python 3.12 and
[uv](https://docs.astral.sh/uv/) on the host for tooling and tests.

```powershell
copy .env.example .env      # then set SECRET_KEY
docker compose up -d        # postgres :5433, redis :6379, s3 :9000,
                            # api :8000, worker, beat, relay, clamav
uv sync                     # host venv: tests, linters, load generator
uv run alembic upgrade head
```

The API is at <http://127.0.0.1:8000>, interactive docs at `/docs` (development
only — production disables them). The Vite frontend runs separately from `web/`
on :5173.

```powershell
curl.exe http://127.0.0.1:8000/healthz
curl.exe http://127.0.0.1:8000/readyz    # db / redis / storage detail
```

Metrics dashboards, tracing and DB panels are an **overlay**, not a second
project — `docker-compose.observability.yml` only adds services and refers to
the base ones, so it must be combined with the base file:

```powershell
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
```

That brings up Prometheus, Grafana, Jaeger, postgres/redis exporters and
cAdvisor on demand; the default `docker compose up` does not. Prometheus loads
the alert rules in `deploy/observability/rules/sfh-alerts.yml` (the thresholds
from [`docs/RUNBOOK.md`](docs/RUNBOOK.md)) and Grafana provisions the overview
dashboard; firing alerts are listed at `http://127.0.0.1:9090/alerts`.

## Checks

```powershell
uv run ruff check .
uv run mypy app
uv run pytest               # full suite; run twice before calling a phase done
uv run alembic check        # model/migration drift
```

The suite uses the real compose services (PostgreSQL, Redis, SeaweedFS). It
does not start the API process: it drives the ASGI app in-process and creates
its own users, so it never touches your dev account or its session.

Migration round-trip (destructive on the target database — CI only, or an
explicitly disposable one):

```powershell
uv run alembic downgrade base
uv run alembic upgrade head
uv run alembic check
```

## Continuous integration

`.github/workflows/ci.yml` runs on every push to `main` and every pull request.
Two blocking jobs:

1. **quality** — `ruff`, `mypy`, the full suite **twice** (flake catch) and the
   migration round-trip + `alembic check`, against real PostgreSQL 16, Redis 7
   and SeaweedFS containers on the runner. The connection URLs are the same
   ones the dev compose stack uses, so there is no CI-only code path.
2. **images** — builds the `api` and `worker` stages of the `Dockerfile` from
   `uv.lock` with `--frozen`, using the GitHub Actions layer cache.

Deployment (VPS, TLS, public URL) is deliberately **not** part of this workflow;
the deliverable is a verified, reproducible image, not a hosted instance.

## How ready is it?

**91/100 for the agreed scope** (backend + CI, deployment excluded). The
scorecard, the evidence behind each row and the exact reasons for the missing
points are in [`docs/BATTLE_TEST.md`](docs/BATTLE_TEST.md) §10 — the short
version:

| Proved | Not proved |
|---|---|
| 450 tests, twice in CI; migrations round-trip | no browser/E2E suite, frontend untested |
| 6 chaos scenarios, 30 assertions, 0 failures | no network partition, no multi-node failover |
| 2 h soak at the knee: no 5xx, no drift, no backlog | one process on one host, generator co-resident |
| 10× data sweep: p99 < 250 ms at 100k files | a single user owning 100k files |
| restore: 184 020 rows, 0 mismatches | object storage is not in the dump; no PITR |
| pip-audit clean, secret scan clean, MIT licence | images pinned by tag, not digest |

With deployment counted — TLS, a public URL, alert routing, an off-host dump
schedule — the same work scores about **76/100**.

## Backup and restore

PostgreSQL is the only source of truth (objects are addressed by keys stored in
it), so a database dump is a complete backup of the metadata plane.

```powershell
# logical dump (custom format, restorable with pg_restore)
docker exec fin-sm-f-postgres-1 pg_dump -U postgres -Fc -d smart_file_handler `
  -f /tmp/sfh.dump
docker cp fin-sm-f-postgres-1:/tmp/sfh.dump .\backups\sfh.dump
```

`scripts/restore_drill.ps1` proves the path restores: it dumps the **disposable**
load database, restores into a scratch database, compares per-table row counts
and drops the scratch again. It refuses to run against anything that is not a
`*_load` database and refuses to reuse an existing scratch.

```powershell
.\scripts\restore_drill.ps1              # dump -> restore -> compare -> drop
.\scripts\restore_drill.ps1 -KeepScratch # keep sfh_restore_drill for inspection
```

Last drill: 12 tables, 30 578 rows, 0 mismatches (`RESTORE DRILL PASSED`).

## Load testing

`loadtest/` is a self-contained harness that runs against a **disposable**
database and its own containers; the dev stack and your browser session are
untouched.

```powershell
.\loadtest\run.ps1 seed -Preset s    # 1 000 users / 10 000 files
.\loadtest\run.ps1 up                # load api :8010 + worker + relay
.\loadtest\run.ps1 smoke
.\loadtest\run.ps1 load              # 1 000 users, 24 min
.\loadtest\run.ps1 down
```

Also available: `stress`, `spike`, `soak`, `depth` (access-check latency by
folder depth), `sweep` (latency by dataset size), `workers` (pipeline
throughput at 1/2/4 workers) and `authbench` (login cost plus an event-loop
probe). Measured results and the optimisation log live in
[`loadtest/REPORT.md`](loadtest/REPORT.md); the chaos, stress, soak and
supply-chain evidence is in [`docs/BATTLE_TEST.md`](docs/BATTLE_TEST.md).

## Configuration

All configuration is environment-only (`app/core/config.py`, pydantic-settings).
`.env.example` documents the common knobs. The ones that matter under load:

| Variable | Default | Purpose |
|---|---|---|
| `ARGON2_CONCURRENCY` | `4` | concurrent password hashes (memory ceiling = count × 64 MiB) |
| `MAX_IN_FLIGHT_REQUESTS` | `64` | per-process admission cap; excess gets `503` + `Retry-After` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `10` / `20` | SQL connections per API process |
| `DB_POOL_TIMEOUT_SECONDS` | `2` | max wait for a pooled connection, then `503 server_busy` |
| `DB_STATEMENT_TIMEOUT_MS` | `30000` | PostgreSQL cancels runaway statements |
| `S3_CONNECT_TIMEOUT` / `S3_READ_TIMEOUT` | `5` / `30` | bounded object-storage I/O |
| `MAX_PENDING_UPLOADS_PER_USER` | `50` | unfinished uploads per account |
| `USER_RATELIMIT_PER_MINUTE` | `600` | global per-account bucket |

Secrets (`SECRET_KEY`, `OPS_TOKEN`, database and S3 credentials) are never
committed; production refuses to start without a strong `SECRET_KEY` and an
`OPS_TOKEN`.

## API surface

| Area | Routes |
|---|---|
| Auth | `POST /auth/register`, `/auth/login`, `/auth/refresh`, `/auth/logout`, `GET /auth/me` |
| Files | `POST /files/init`, `/files/{id}/complete`, `GET /files`, `/files/{id}`, `/files/{id}/url`, `PATCH`, `DELETE` |
| Folders | `POST /folders`, `GET /folders/{id}`, `/folders/{id}/children`, `PATCH`, `POST /folders/{id}/move`, `DELETE` |
| Sharing | `POST/GET /folders|files/{id}/grants`, `PATCH/DELETE .../grants/{grantee}` |
| Links | `POST/GET /files/{id}/links`, `DELETE /links/{id}`, anonymous `/s/{token}` |
| Search | `GET /search?q=&kind=&label=&folder_id=` |
| Trash | `GET /trash`, `POST /files|folders/{id}/trash|restore`, `DELETE /trash/{type}/{id}` |
| Labels | `GET /labels`, `GET /labels/{id}/files` |
| Ops | `GET /healthz`, `GET /readyz`, `GET /metrics` (bearer-gated when `OPS_TOKEN` is set) |

## Documentation

- [`docs/SPEC.md`](docs/SPEC.md) — the phase-by-phase specification
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — module map and request flow
- [`docs/SECURITY.md`](docs/SECURITY.md) — threat model and deliberate trade-offs
- [`docs/SCALING.md`](docs/SCALING.md) — capacity model and 10k/100k/1M plan
- [`docs/RUNBOOK.md`](docs/RUNBOOK.md) — what to do when something looks wrong
- [`docs/BATTLE_TEST.md`](docs/BATTLE_TEST.md) — chaos, stress, soak and supply-chain results
- [`docs/WORKFLOW.md`](docs/WORKFLOW.md) — how the phases were built and tested
- [`docs/adr/`](docs/adr/) — architecture decision records
- [`PROGRESS.md`](PROGRESS.md) — what shipped in each phase, with evidence

## Licenses

Application dependencies are MIT/Apache-2.0/BSD. PyMuPDF (AGPL-3.0) is imported
by the worker only and is treated as a separately-run component; Grafana
(AGPL-3.0) and ClamAV (GPL-2.0) run as separate containers. The full ledger,
including the load-testing tool (Locust, MIT), is in `MIGRATION_PLAN.md` §7.
No paid SaaS is required to run any part of this repository.

The project itself is [MIT licensed](LICENSE).

The project itself is [MIT licensed](LICENSE).
