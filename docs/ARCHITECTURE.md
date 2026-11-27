# Architecture

smart-file-handler is an async FastAPI service that stores uploads in
S3-compatible object storage and organizes them with Drive-style folders,
sharing, quotas and asynchronous scan/label pipelines.

The design is optimized for three properties in this order:

1. **Correct under concurrency.** Authorization, quota and state transitions are
   decided inside PostgreSQL with one conditional statement per decision, never
   by read-modify-write in Python.
2. **No lost work.** Every DB state change that needs background work writes an
   outbox row in the same transaction; the relay is the only publisher.
3. **Cheap to run.** One PostgreSQL, one Redis, one object store, one worker
   fleet. No message broker beyond Redis, no service mesh, no external queue.

## Component view

```mermaid
flowchart LR
    U[Browser / API client] -->|Bearer JWT, JSON| API[FastAPI API<br/>routers → services → repositories]
    U -->|presigned PUT / GET| S3[(S3-compatible object storage<br/>SeaweedFS dev · S3/R2 prod)]

    API -->|one session per request| PG[(PostgreSQL 16<br/>folders · files · permissions<br/>outbox · audit_log)]
    API -->|token buckets| RD[(Redis<br/>rate limiting)]
    API -.->|outbox INSERT in the same tx| PG

    RELAY[Relay loop<br/>claims outbox rows] --> PG
    RELAY -->|send_task| RDQ[(Redis broker<br/>Celery queue)]
    BEAT[Celery beat<br/>sweep_once every 60s] --> RDQ

    W[Celery worker<br/>concurrency 1] --> RDQ
    W --> PG
    W --> S3
    W --> AV[ClamAV clamd<br/>INSTREAM scan]
    W -->|CLIP labels / PyMuPDF text| ML[ML models<br/>stubbed by default]
```

| Layer | Location | Rule |
|---|---|---|
| HTTP | `app/api/routers/` | Routers parse/validate and call services. No SQL. |
| Domain | `app/services/` | Every method takes `actor`, calls `AccessService.resolve_role` first, orchestrates repositories. |
| SQL | `app/repositories/` | The only place SQLAlchemy statements are built. Keyset pagination only. |
| Models | `app/db/models/` | SQLAlchemy 2 typed mappings, explicit `ON DELETE` on every FK. |
| Async | `app/workers/` | Outbox relay, Celery tasks, sweeper, pipelines. Workers build their own NullPool engine per task. |
| Cross-cutting | `app/core/` | Config, errors, logging, rate limiting, metrics, tracing, headers, body limits. |

## Upload → outbox → relay → worker

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as API
    participant P as PostgreSQL
    participant S as Object storage
    participant R as Relay
    participant Q as Redis / Celery
    participant W as Worker
    participant V as ClamAV

    C->>A: POST /files/init (name, size, folder)
    A->>P: conditional quota reserve + INSERT files(pending_upload)
    A->>P: INSERT outbox? (no — work exists only after complete)
    A-->>C: 201 {file_id, presigned PUT}

    C->>S: PUT bytes (presigned, short TTL)
    C->>A: POST /files/{id}/complete
    A->>S: HEAD/GET metadata, sha256 stream, sniff type
    A->>P: UPDATE files SET status='uploaded' WHERE status='pending_upload'<br/>+ INSERT outbox('file.uploaded', {file_id, traceparent})
    A-->>C: 202 Accepted

    R->>P: SELECT ... FOR UPDATE SKIP LOCKED (batch) + attempts++
    R->>P: COMMIT claim (before any network I/O)
    R->>Q: send_task('process_file', headers={traceparent})
    R->>P: UPDATE outbox SET published_at=now()

    Q->>W: deliver process_file
    W->>P: UPDATE files SET status='processing' WHERE status='uploaded'
    W->>S: download object to temp file
    W->>V: INSTREAM scan
    alt infected
        W->>P: status='quarantined' + quota release + outbox('storage.delete')
    else clean
        W->>P: labels / extracted text / doc topic (kind pipeline)
        W->>P: UPDATE files SET status='done' WHERE status='processing'
    end
```

Why the payload carries `traceparent`: a DB row is the only thing that survives
the process boundary between the API and the relay. When tracing is enabled the
API injects the current W3C context into the outbox payload, the relay extracts
it and publishes the task as a child span, and Celery's instrumentation continues
the same trace in the worker. One upload is one trace.

## Authorization model

A resource is visible to an actor through exactly one resolved role:

- `owner` — the `user_id` on the file/folder, or a granted ancestor's owner;
- `editor` / `viewer` — a direct grant on the item or on any ancestor folder;
- `None` — no access; every service raises `NotFoundError` (404).

Folders are an adjacency list (`parent_id`). Role inheritance is one recursive CTE
with a depth cap of 20 (`docs/adr/0001`). Files inherit from their containing
folder chain, matched by their own `folder_id`. Trash is a flag on the top-level
item; non-owners resolve to `None` anywhere inside a trashed chain.

## Async pipeline invariants

- **Outbox is the only bridge.** The API never enqueues to Celery. `outbox` rows
  are inserted in the same transaction as the state change they announce.
- **At-least-once delivery.** The relay claims with `SKIP LOCKED`, publishes, then
  stamps `published_at`; a crash in between republishes. Every task is idempotent
  through conditional `UPDATE ... WHERE status IN (...)`.
- **Two transactions per task.** Claim `uploaded → processing` and commit; run the
  pipeline with no transaction open; mark `processing → done` in a second
  transaction. A worker killed mid-pipeline leaves `processing`, which a
  redelivery or the sweeper's rescue finishes.
- **Workers own their engine.** Each task invocation creates a NullPool engine and
  disposes it in `finally`; forked processes never share the API's pool.
- **Bounded batches.** Purges delete `PURGE_BATCH_SIZE` files per transaction,
  releasing quota and writing `storage.delete` outbox rows in the same batch.

## Observability (Phase 11)

```mermaid
flowchart LR
    API[api :8000 /metrics] --> PROM[Prometheus :9090]
    RELAY[relay :9102] --> PROM
    WORKER[worker :9101] --> PROM
    PGX[postgres-exporter :9187] --> PROM
    RDX[redis-exporter :9121] --> PROM
    CAD[cAdvisor :8080] --> PROM
    PROM --> GRAF[Grafana :3000<br/>sfh-overview dashboard]
    API -->|OTLP/HTTP| JAE[Jaeger :16686/:4318]
    RELAY -->|OTLP/HTTP| JAE
    WORKER -->|OTLP/HTTP| JAE
```

The observability stack is a **separate compose overlay**, started on demand:

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
```

It is not part of the default stack: it costs ~1.1 GB of RAM on a 16 GB host and
must not run alongside Locust. Grafana is AGPL-3.0 and runs as its own container
(see `MIGRATION_PLAN.md` §7).

In development every published port — including this overlay — is bound to
`127.0.0.1`. `OPS_TOKEN` is empty there. In production `/metrics` and the detailed
`/readyz` require `Authorization: Bearer <OPS_TOKEN>` (the app refuses to start
without a token), Prometheus scrapes over the internal network with
`authorization.credentials_file`, and the public reverse proxy additionally denies
`/metrics`, `/readyz`, `/docs`, `/redoc` and `/openapi.json`.

Metrics are process-local and use the default Prometheus registry:

| Metric | Source | Meaning |
|---|---|---|
| `sfh_http_requests_total{method,route,status}` | API | responses by endpoint function and status |
| `sfh_http_request_duration_seconds_bucket{method,route}` | API | latency histogram |
| `sfh_http_requests_in_flight` | API | concurrent requests |
| `sfh_db_pool_connections{state}` | API | SQLAlchemy pool checked_out/size/overflow |
| `sfh_rate_limited_total{surface}` | API | 429s by bucket |
| `sfh_quota_rejections_total` | API | `409 quota_exceeded` |
| `sfh_outbox_unpublished_rows`, `sfh_outbox_oldest_unpublished_age_seconds` | relay | backlog and lag |
| `sfh_celery_queue_depth` | relay | broker `LLEN` |
| `sfh_job_duration_seconds_bucket{task,status}` | worker | task wall time |
| `sfh_job_failures_total{task,reason}` | worker | terminal failures only |

`pg_stat_statements` is enabled by `20261120_pg_stat_statements` plus
`shared_preload_libraries` in compose; it is the evidence source for Phase 12's
"first bottleneck" analysis.

## Deployment shape (Phase 13 target)

One host runs the compose stack behind a TLS-terminating reverse proxy. The API,
relay, worker, beat and ClamAV are separate containers, so a worker crash cannot
stop uploads and a relay crash cannot stop sweeps. State lives in named volumes
(Postgres, Redis AOF, object storage) and is backed up with `pg_dump` plus an
object-store copy.
