# M — Observability & operations

Three signals (metrics, traces, logs) plus two endpoints (`/healthz`,
`/readyz`) and one rule: an operator should be able to answer "is it healthy,
what is slow, and which request was that?" without attaching a debugger.

## Metrics

`app/core/metrics.py` — one module, one Prometheus registry, one scrape
endpoint per process. The API, the relay and the worker each expose their own;
a dashboard joins them by metric name.

| Metric | Type | Emitted by | Answers |
|---|---|---|---|
| `sfh_http_requests_total{method,route,status}` | counter | API | traffic and error mix per endpoint |
| `sfh_http_request_duration_seconds{method,route}` | histogram | API | p50/p95/p99 per endpoint |
| `sfh_http_requests_in_flight` | gauge | API | current concurrency vs the admission cap |
| `sfh_requests_shed_total` | counter | API | how often admission control refused work |
| `sfh_db_pool_timeouts_total` | counter | API | how often the pool ran dry |
| `sfh_rate_limited_total{scope}` | counter | API | which limiter is firing |
| `sfh_quota_rejections_total` | counter | API | uploads refused for storage quota |
| `sfh_db_pool_connections{state}` | gauge | API | checked-out vs idle connections |
| `sfh_outbox_unpublished_rows` | gauge | relay | backlog depth |
| `sfh_outbox_oldest_unpublished_age_seconds` | gauge | relay | **the** pipeline-lag alert |
| `sfh_celery_queue_depth` | gauge | relay | broker backlog |
| `sfh_job_duration_seconds{task,outcome}` | histogram | worker | per-task cost |
| `sfh_job_failures_total{task,reason}` | counter | worker | retryable vs terminal failures |

### Cardinality is a design constraint

The `route` label is the endpoint **function name** (`list_files`, `init_upload`),
or a UUID-normalised path for unmatched requests — never a raw path. A
`file_id` label would mint one series per upload and take Prometheus down before
it ever helped. `route_label()` in `app/core/metrics.py` is the single place
that decides this.

## Tracing

`app/core/tracing.py`. Opt-in (`OTEL_ENABLED=false` by default): with no
provider, the global tracer is a no-op, no instrumentor is installed and no
`traceparent` reaches the outbox. The hot path is identical unless asked
otherwise.

The interesting part is cross-process propagation. A trace starts at the API,
but the work finishes in a worker after passing through PostgreSQL and Redis —
no in-memory context survives that. The W3C `traceparent` header is therefore
stored **in the outbox payload**, in the same row as the work, and the relay
extracts it before publishing. One trace covers API → outbox → relay → Celery →
worker → S3/clamd.

Exporter is OTLP/HTTP, not gRPC: one pure-Python wheel, no native extension in
the image, and Jaeger's all-in-one accepts it.

## Logs

`app/core/logging.py`.

- structlog, JSON by default (`LOG_FORMAT=console` for local reading), one line
  per event, uvicorn's own access/error logs routed through the same formatter so
  every stdout line has the same shape.
- `request_id` lives in a `contextvar` and is bound by `RequestIdMiddleware`,
  which is installed **outermost** so a request rejected by another middleware
  (413 fast path, admission 503) still gets an id and a correlated log line.
  Inbound `X-Request-ID` is honoured; otherwise a UUID is minted. It is returned
  in the response header and in every error envelope.
- Secrets are never logged: passwords, tokens, presigned URLs and cookies are
  either absent from log calls or redacted at the boundary. This is asserted by
  a test, not by convention.

## Health and readiness

- `GET /healthz` — process liveness only. Never touches a dependency, so it
  stays `200` while the process is merely busy. Admission control exempts it.
- `GET /readyz` — dependency probe (PostgreSQL, Redis, object storage) with
  per-dependency detail. `503` when a hard dependency is down, and the payload
  names which one. This is what a load balancer should use.
- Both are exempt from admission control; shedding them would remove an
  instance from rotation exactly when an operator needs to see why it is busy.

## Operational access control

`app/core/ops.py`. `/metrics` and detailed `/readyz` are useful to an operator
and to an attacker mapping the service, so they require `Authorization: Bearer
$OPS_TOKEN` whenever a token is configured — and production **refuses to start**
without one (`app/core/config.py`). Development stays frictionless because
compose publishes ports on `127.0.0.1` only. Fail-closed: if production somehow
runs tokenless, the endpoints answer `404` rather than publishing telemetry.

## Dashboards and alerts

`docker-compose.observability.yml` runs Prometheus + Grafana + Jaeger (all
open-source; Grafana and Jaeger are separate containers). The alert rules worth
having, in priority order:

1. `sfh_outbox_oldest_unpublished_age_seconds > 120` — the pipeline is stalled;
   files stay `uploaded` and users see no labels.
2. `/readyz` failing on any instance — a hard dependency is down.
3. `sfh_db_pool_timeouts_total` increasing — the pool is saturated; read
   `pg_stat_statements` before touching `DB_POOL_SIZE`.
4. `sfh_requests_shed_total` increasing — the process is at its admission cap;
   add replicas.
5. `sfh_job_failures_total{reason="terminal"}` — data-shaped failures that will
   not retry away.

## What the load test taught us to measure

The first 1 000-user run produced 500s with no obvious owner. The metrics that
made it obvious were `sfh_db_pool_connections{state="checked_out"}` pinned at
30/30 and `sfh_http_requests_in_flight` far above the pool, while
`pg_stat_statements` showed every query under 8 ms. The database was not the
bottleneck; the app was queueing. That is why admission control and
`sfh_requests_shed_total` exist — a shed is now a metric, not a mystery 500.
