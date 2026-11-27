# Why this design

Plain-language notes for every choice a reviewer is likely to ask about. The
detailed mechanics live in `docs/ARCHITECTURE.md`; this file is the "why".

## FastAPI + async SQLAlchemy

The workload is I/O-bound: every request talks to Postgres and often to object
storage. Async lets one API process hold many in-flight requests on a single
thread, which keeps the free-tier footprint small without a worker-per-request
model. FastAPI gives typed request/response models (the same models generate the
OpenAPI docs) and dependency injection, which is how `get_session`,
`get_current_user` and the service factories are wired.

SQLAlchemy 2's typed mappings keep the schema in Python, and Alembic owns the DDL.
Routers never build queries: that rule makes it possible to point at exactly one
file when a query needs an index or a plan.

## PostgreSQL for everything stateful

One database holds folders, files, permissions, links, audit rows, outbox rows and
idempotency keys. That buys real transactions across things that must agree:
"reserve quota and create the row" and "change status and enqueue the work" are
single commits. A separate queue database or a cache-based permission store would
reintroduce dual writes — the exact failure mode this migration removed.

`tsvector` + `pg_trgm` for search and recursive CTEs for the folder tree mean no
extra search cluster and no denormalized permission table to keep in sync.

## Adjacency list + recursive CTE (not a closure table)

`parent_id` is the simplest correct representation of a tree: moves are one
`UPDATE`, renames touch one row, and there is no second table to corrupt. Reads
pay for a recursive CTE, capped at depth 20. At this scale (depth is a human
folder depth, not a data dimension) that is a handful of index lookups per
authorization check. A closure table becomes worth it when writes are rare and
deep reads dominate; the load test in Phase 12 is the evidence that would justify
it, and `docs/SCALING.md` records the trigger. Building it now would be an
unmeasured optimization with a permanent consistency cost.

## Transactional outbox + relay (instead of enqueueing from the API)

If the API committed "file is uploaded" and then called Celery, a crash between
the two would leave a file that never gets scanned — silently. If it called Celery
first and the commit failed, a worker would process a file that does not exist.
The outbox removes the gap: the state change and the announcement are one commit,
and the relay is the only process that publishes. Delivery becomes at-least-once,
which is acceptable because every task is idempotent.

The relay claims rows with `SKIP LOCKED` and commits the claim before any network
I/O, so row locks never span a broker call. Sending is done in a thread because
kombu is synchronous and must not block the event loop. No retry cap is deliberate:
the realistic failure is broker downtime, and a cap would strand every row after a
long outage.

## Celery + Redis (instead of ARQ or a cloud queue)

The migration started on ARQ and moved to Celery because Celery gives the
operational features this design needs out of the box: acks-late with
`reject_on_worker_lost`, soft/hard time limits, beat schedules, and a visibility
timeout that can be set strictly above the hard limit. Redis is already required
for rate limiting, so the broker adds no new service. No result backend is
configured: the `files` row is the result, and nothing waits on a task's return
value.

## Presigned URLs (uploads never traverse the API)

Uploading through the API would spend API CPU, memory and bandwidth on bytes that
belong in object storage, and would make the API a single point of failure for
large transfers. Instead the API reserves quota, creates a `pending_upload` row and
signs a short-lived PUT. The client talks to storage directly; the API only
confirms the result. The same idea applies to downloads: `GET /files/{id}` returns a
short-lived presigned GET, so file bytes never pass through Python.

## sha256 without dedup

Hashing still happens at `/complete`, but only as an integrity check: the stored
bytes must match the hash the API recorded. Reusing an existing blob for a second
user (v2's per-user dedup) was cut: it leaks the existence of other users' content
through timing and quota effects, and makes deletion semantics ambiguous. Storage
is cheap; correctness is not.

## 404 instead of 403

A 403 says "this exists, you just may not see it". That is an enumeration oracle.
Every authorization failure in this service is a 404 with the same envelope as a
genuinely missing id. The trade-off is that debugging a permission problem is
slightly harder; the authz matrix tests replace that debuggability.

## Stateless API (no authz or link cache)

Any authorization decision or link-validity answer cached in-process would survive
a revocation until the cache expires or the process restarts — and would differ
between replicas. The API keeps no such cache: every request re-resolves the role
from the database. The cost is one recursive query per resource access; the benefit
is that "revoked" means "revoked on the next request", which is what the UI and
the security model promise.

## Token-bucket rate limits in Redis (Lua)

A fixed window allows a 2× burst at the window edge. A token bucket refills
continuously and still allows a legitimate burst up to capacity. Doing refill,
spend and persist in one Lua script makes it atomic across API replicas — the v2
version did `INCR` then `EXPIRE` in two round trips and needed a repair branch for
the race between them.

Phase 11 adds a coarse per-IP bucket on top of the per-`(email, IP)` bucket,
because otherwise an attacker can spray many distinct emails and get a fresh
bucket for each. The same reasoning gives public links a coarse per-IP bucket
spent before the token+IP one, and every authenticated request a global
per-account bucket keyed by user id — not by IP, which would punish NAT and reward
IP rotation. The limiter fails open when Redis is down: an unavailable cache
should not take down login, and argon2's cost still bounds guessing.

## Soft-delete trash with asynchronous purge

Trashing is a flag on the top-level item, so a whole subtree disappears from every
surface at once and restore is one update. Quota stays charged while trashed,
otherwise trashing would be a free way to exceed the quota. Permanent deletion is
asynchronous and batched: deleting a 100k-file folder inside one HTTP request
would hold a huge transaction and time out. The API writes a purge event and
returns `202`; the worker deletes in bounded batches, each batch atomically
releasing quota and writing its own storage-cleanup event.

## ClamAV as a separate container

Scanning is the one job that needs a large signature database (~250 MB) and a
stateful daemon. Running it in its own container isolates its memory and lets the
worker treat "clamd unreachable" as a retryable condition instead of a crash.
ClamAV is GPL-2.0; it is never linked into the app image, only spoken to over TCP
in the compose network (flagged in the dependency ledger).

## ML stubbed by default (`ML_STUB=1`)

Real CLIP weights cost ~1.5 GB of RAM and seconds per image. Development, CI and
the load test use deterministic stubs so the pipeline's state machine is exercised
without that footprint. The real path is a separately gated run; when it ran, it
found two real bugs (the model/weight pairing and the missing CLIP logit scale)
that the stub could never surface. Stubs are a testing tool, not a claim that the
model works.

## Prometheus + OpenTelemetry (both, not one)

Metrics answer "how much / how slow / how many failures" cheaply and are always
on. Traces answer "where did this one upload spend its time across four
processes" and are sampled/opt-in because they are expensive. The outbox payload
is the trace carrier across the process boundary; `request_id` and `trace_id` in
the logs tie the two together. Jaeger is used instead of Tempo because it is a
single container with a UI and an in-memory store — the right size for this
project.

## Bounded metric labels

The HTTP route label is the endpoint function name; anything unrouted (a 404, a
scanner probing paths) collapses into one `unmatched` series. Labelling by raw
path — even with UUIDs masked — would let an attacker mint a new time series per
request and take down Prometheus. This is the same reason keyset pagination exists
instead of `OFFSET`: unbounded cardinality is a performance bug that only shows up
under real data.

## An explicit public surface (allowlist + tests)

"Every endpoint requires auth except the ones we chose to publish" is a policy; a
test that walks the live router table turns it into an invariant. A new route
either appears in the allowlist — a deliberate review of the public surface — or
it must depend on `get_current_user`, otherwise the suite fails. The same idea
drives the ops guard: `/metrics` and detailed `/readyz` describe the service to an
attacker as much as to an operator, so they sit behind a constant-time bearer
token in production, and the app refuses to boot without one. `Cache-Control:
no-store` and `default-src 'none'` are the same reasoning applied to the browser:
this origin serves JSON, never documents, so nothing should cache it and nothing
should be allowed to load from it.

## One host, Docker Compose

The deployment target is a 16 GB PC behind Tailscale Funnel: free, HTTPS, and
capable of running Postgres, Redis, object storage, the API, the worker and
ClamAV. Kubernetes or a cloud PaaS would add cost and moving parts without
changing a single line of application code. The same compose files run on a
larger host (Oracle A1 is the planned upgrade), so the deployment is not a
throwaway.
