# Security notes

Decisions that trade one security property for another. Each entry records the
choice, the alternative, and why.

## Share-by-email reveals whether an account exists (Phase 8)

`POST /folders/{id}/grants` and `POST /files/{id}/grants` take an email address.
An email that has no account returns `404 not_found` — the same envelope as a
target the actor cannot see — so a caller cannot tell "account does not exist"
from "you may not share that item". That is deliberate: the feature only works
if the owner can learn a typo'd or unregistered address produced nothing, and
returning 200 with a silent no-op would make sharing look successful when it
isn't.

**Trade-off:** an authenticated user can probe whether an arbitrary email has an
account here, at the rate limit below. This is a normal Drive-style sharing
surface; the alternative (opaque "invite pending" rows) is out of scope for v3
(no email delivery exists, so invites could never be accepted).

**Mitigations in place:**

- `SHARE_EMAIL_RATELIMIT_PER_MINUTE` (default 20) per `sha256(email) + IP`
  token bucket — the same limiter auth uses, so probing is slow and logged.
- The endpoint requires an authenticated actor with **owner** access to the
  target, so random accounts cannot enumerate at all.
- Unknown-email responses are identical in body/code to other not-found
  responses; no address echo in the message.

## Public share links (Phase 8)

- Token: `secrets.token_urlsafe(32)` (~256 bits). Only its SHA-256 hex is
  stored (`share_links.token_hash`, unique index); the plaintext is returned
  exactly once at creation and never again, so a database read cannot mint a
  working link.
- Password (optional): argon2id via the same hasher as user passwords. The
  password is supplied per request as `?pw=` — there is no cookie or session,
  so a revoked/expired link cannot be kept alive by client state.
- Revoked / expired / wrong-or-missing password / unknown token all return the
  **same** `404 not_found` body. No response distinguishes the cases, so a
  guessed token reveals nothing about whether it ever existed.
- Link validity is never cached: every request re-reads the row and the target
  (and its ancestor chain), so revocation and trash apply on the next request.
- **Presigned URLs already issued keep working until they expire.** A download
  URL is a 300-second (`FILE_URL_EXPIRE_SECONDS`) S3-presigned GET; revoking the
  link blocks the *next API request*, not a URL a viewer already holds. This is
  the same bounded window `GET /files/{id}` has and cannot be shortened without
  proxying bytes through the API (out of scope). Operators should treat
  "revoked" as "no new URLs", and the audit trail as the record of when the
  door was closed.
- Anonymous responses set `Cache-Control: no-store`, `Referrer-Policy:
  no-referrer` and `X-Content-Type-Options: nosniff` on **every** response under
  `/s/` — including `404`, `403`, `422` and `429`. The headers live in an ASGI
  middleware (`app/core/security_headers.py`), not in the handlers, because the
  error responses are produced by exception handlers the route body never
  reaches. A `404` is heuristically cacheable by RFC 9111, so `no-store` there
  is a control, not decoration.
- Anonymous visibility is stricter than the owner's views (Phase 8.5): a public
  surface exposes files whose status is **not** `quarantined`, `pending_upload`
  or `failed`. A pending upload has no verified bytes (its presigned URL would
  404 at S3) and a failed file is permanently broken; quarantined is unsafe.
  Authenticated surfaces (owner listings, `GET /files/{id}`, `/shared-with-me`)
  keep the Phase 8 rule — only `quarantined` is hidden — so a grantee can still
  poll an upload.
- Creating a link on a **quarantined** file is `422 target_not_shareable`:
  quarantine is terminal (the scan pipeline deleted the bytes), so the link
  would be a permanently dead URL. Creating one on a **trashed** target is
  allowed: restore revives its links (tested), so it is a reversible mistake.
- Rate limit: `PUBLIC_LINK_RATELIMIT_PER_MINUTE` (default 60) per
  `token + IP`. Unknown tokens create one bucket per token/IP pair; buckets
  expire with the limiter TTL, so random-token floods are bounded in time, not
  unbounded in memory. The limiter hashes the token before building the Redis
  key (the same sha256 key derivation auth uses), so no plaintext token
  reaches Redis.
- Downloads are 5-minute presigned GETs. `allow_download=false` on a
  non-image target yields metadata only (no URL at all); an explicit
  `?download=true` on such a link is `403 download_forbidden`. Images remain
  viewable inline (that is rendering, not a download), matching
  `GET /files/{id}`.
- A folder link reaches **descendants only** (recursive CTE, depth cap 20);
  siblings, parents and the owner's other roots are `404` by the same rule
  that hides them from a grantee.
- A quarantined or trashed target resolves to the same `404`, so a link never
  outlives the safety state of its target.

## Search visibility (Phase 9)

`GET /search` is a collection endpoint, so there is no object whose existence a
`404` could protect: an actor who may not see a file gets an **empty page**,
never a hint that something matched. The one exception is the two *resource*
filters, where the id itself is the secret:

- `folder_id` must be a folder the actor can already resolve (owned, granted, or
  inside a granted subtree). An unreachable id - including a grant's *parent* or
  *sibling* - is `404 not_found`, identical to an id that never existed.
- `label` must be a label the **actor** owns. Labels are per-user rows, so
  "somebody else's label id" and "no such label" are the same `404`.

The visibility predicate is the same three-way rule `AccessService` applies
(owned OR direct file grant OR inside a granted folder subtree), expressed as a
set so it stays index-friendly. It is evaluated **per request** and never
memoized: a revoked grant, a trashed folder, or a newly quarantined file
disappears from the very next query (`tests/search/`, plus the live E2E).

Two status rules differ from the browse endpoints on purpose:

- `quarantined` is **hidden from search entirely** - a file whose bytes were
  deleted for safety must not be discoverable by name.
- `pending_upload` and `failed` remain searchable. A hit is a *pointer*, not a
  grant: `GET /files/{id}` re-applies its own status rules, so listing the row
  leaks nothing that browsing the folder would not.

Payloads are metadata only - no presigned URL and no `ts_headline` snippet. A
URL in a search response would be a second authorization surface with its own
300-second lifetime; the client follows up with the endpoint that re-checks
access when the bytes are actually requested.

A query with neither a term nor a filter is `422 empty_query` rather than a
listing, so `/search` cannot be turned into a "dump the drive" route with
weaker guards than `/files`.

## Trash, purge, and the audit trail (Phase 10)

**Trash is a flag, not a move.** `files.deleted_at` / `folders.deleted_at` are set
on the *top-level item only*; descendants inherit the state through their ancestor
chain. That single rule gives three properties:

- A trashed subtree is **invisible to every non-owner** immediately, because
  `AccessService`'s trash rule refuses to resolve a role through a trashed folder
  (grant or not). The owner keeps access — the trash is theirs to restore.
- The owner's *mutations* inside a trashed subtree return `422 trashed` /
  `422 parent_trashed`, not `404`. This is deliberate: the owner is allowed to know
  the item exists (it is in their trash), and a state conflict is the honest answer.
  Non-owners get the same `404` they get for anything else they cannot see, so the
  trash state never leaks to a grantee.
- Trash and restore are **idempotent**: a repeated call is a no-op and writes no
  second audit row. The one exception is a file trashed while it was still a
  `pending_upload`: that call discards the row outright (see below), so a second
  call finds nothing and returns `404`.

`GET /trash` lists **top-level items only** — a file inside a trashed folder is not
independently restorable, so surfacing it would offer an action that cannot work.
Its cursor is opaque and tampered cursors are `422 bad_cursor`, so the listing
cannot be used to probe another account's item ids.

**Quota stays charged while trashed.** A file in the trash still occupies the bytes
its reservation paid for; releasing at trash time would let a user exceed the quota
by trashing instead of deleting. The reservation is released by the **purge**, and
a quarantined row is *skipped* there because quarantine already released it — the
one place a double release could otherwise hand out free space. Guarded release
(`storage_used_bytes >= n`) is the second net: the counter can never go negative or
steal another upload's reservation.

**Permanent delete is asynchronous by design.** `DELETE /files/{id}` and
`DELETE /trash/{type}/{id}` never delete bytes or (for folders) rows inside the
request. The API writes `file.purge` / `folder.purge` to the outbox and returns
`202`; the relay dispatches the worker, which removes rows in
`PURGE_BATCH_SIZE` transactions, releasing quota and inserting one `storage.delete`
outbox event **in the same transaction** as each batch. Two consequences worth
recording:

- **No row without its cleanup event, and no event without its row change.** The
  transaction is the invariant; a crash between batches loses nothing and resumes
  at the next one (tested by killing the worker 5 batches into a 5,000-file purge).
- **A restored target wins.** Every purge statement is conditional on
  `deleted_at IS NOT NULL` and the folder row is deleted *last*, so a restore that
  races a purge serializes behind it and turns the rest of the purge into a no-op
  instead of destroying a live subtree. A restore also deletes a purge event the
  relay has not claimed yet, so the ordinary "delete, then undo" case never reaches
  the worker at all; once a batch is in flight, the conditional deletes are the
  bound (a restore can land between two batches — the rows already purged stay
  purged, the rest of the subtree survives).

Repeated purge requests are deduped while an unpublished event exists: pressing
delete twice queues one job, not two. That check is read-then-insert, so
concurrent requests for the same item are serialized with a per-item
`pg_advisory_xact_lock` (the retention sweeper takes the same lock): without it,
eight parallel `DELETE /trash/...` calls each saw "no event yet" and wrote eight
events plus eight `*.purged` audit rows for one user action. The item is only
purgeable while it is a **top-level** trash entry owned by the caller; anything
else (a live item, another user's item, a ghost id, a nested item) is the same
`404`.

**Audit trail.** Rows are written in the *same transaction* as the state change they
describe, so a rolled-back action can never leave an audit row (and a committed one
can never lose it): `auth.login`, `share.granted` / `share.role_changed` /
`share.revoked`, link create/revoke, `file.trashed` / `file.restored` /
`file.deleted` / `file.purged`, `folder.trashed` / `folder.restored` /
`folder.purged`.

- **Login is success-only** (`{ip, family_id}`). Failed passwords are *not* logged
  here: the rate limiter already counts them without storing an email, and an
  append-only table is a bad place to accumulate password guesses (no expiry path
  exists — see `docs/SCALING.md`). The trade-off is that brute-force forensics live
  in the rate-limit counters and logs, not in `audit_log`.
- **Append-only by construction.** `AuditLogRepository` has an `insert` method and
  nothing else; no update or delete path exists in the codebase. The FK to `users`
  is `ON DELETE SET NULL`, so deleting an account preserves its history and blanks
  only the actor.
- **`*.purged` records the request, not the worker's completion.** `audit_log` is
  user-action-shaped and the purge worker has no actor, so the row is written when
  the owner asks for permanent deletion. A restore that cancels an unclaimed purge
  therefore leaves a `*.purged` row describing a request that was undone; the
  trailing `*.restored` row tells the whole story. The worker's own completion is
  logged (`purge_folder_done` / `purge_file_done`), not audited.
- **No audit purge.** The open question (may NULL-actor rows be purged?) is
  unanswered, so no retention code exists for this table. Partitioning — the
  mechanism that would make an eventual policy cheap — is planned in
  `docs/SCALING.md`, not implemented.

**Labels are per-user rows.** `GET /labels` and `GET /labels/{id}/files` are scoped
by `labels.user_id`: another account's label id is indistinguishable from a ghost
id (`404`), so the browse surface cannot be used to enumerate other users' labels or
their file counts. Both listings are keyset-paginated and exclude trashed files and
files inside trashed folders, matching the drive view.

## Unauthenticated surface (Phase 11 — explicit allowlist, enforced by tests)

The API answers exactly these paths without a bearer token:

| Path | Why it is public | Abuse control |
| --- | --- | --- |
| `/` | liveness of the process and its name only (`service`, `status`) | none needed |
| `/healthz` | constant `{"status": "ok"}`, leaks nothing | none needed |
| `/auth/register`, `/auth/login` | mint the first credential | per-(email,IP) + coarse per-IP bucket |
| `/auth/refresh`, `/auth/logout` | act on the refresh token in the body | per-IP bucket, token length cap |
| `/s/{token}` (+ `/folders/…`, `/files/…`) | share links are the product feature | token+IP and coarse per-IP buckets |
| `/readyz` | readiness probe | **Bearer `OPS_TOKEN` when configured; always in production** |
| `/metrics` | Prometheus scrape | **Bearer `OPS_TOKEN` when configured; always in production** |

Every other route depends on `get_current_user` (directly, or through a service
dependency), and `tests/test_public_surface.py::test_every_route_is_public_by_allowlist_or_authenticated`
walks the real router table and fails if a route is neither on this list nor
guarded. A stale allowlist entry also fails the suite, so a deleted route cannot
silently bless a future one with the same path.

`/readyz` names the failing dependency and `/metrics` exposes route names, status
codes, latency and outbox backlog — reconnaissance material — so both are behind a
constant-time Bearer check (`app/core/ops.py`). In development the token is empty
and the whole stack is bound to `127.0.0.1`; in production `OPS_TOKEN` is
**required** and the app refuses to start without a ≥32-character value. The
check fails closed (404) if an app is somehow built with `ENV=production` and no
token.

Development-only extras: `/docs`, `/redoc`, `/openapi.json` are **disabled in
production** (a complete map of every route, parameter and schema is free
reconnaissance) and the CSP is relaxed for them in development only, because
Swagger UI loads its assets from a CDN.

### Production requirements (checked in Phase 13, documented here)

These are deployment invariants, not code paths:

- Only the reverse proxy publishes a port; Postgres, Redis, object storage and
  the API stay on the internal network. The dev compose file binds every published
  port to `127.0.0.1` for the same reason.
- `OPS_TOKEN` is set to a random ≥32-character value and the reverse proxy also
  denies `/metrics`, `/docs`, `/openapi.json` and `/readyz` on the public
  hostname; Prometheus scrapes the API over the internal network with an
  `authorization.credentials_file`.
- Redis runs with `requirepass`; object storage uses a scoped key limited to the
  app bucket instead of the admin credentials; Postgres, Redis and Grafana get
  distinct strong secrets.
- TLS terminates at the proxy, which forwards `X-Forwarded-*`; uvicorn runs with
  `--proxy-headers --forwarded-allow-ips=<proxy>` so the rate limiter and the
  audit trail see the real client, not the proxy.

## Threat model (Phase 11)

Scope: the HTTP API and the async pipeline. The web client and the host OS are out
of scope; the deployment (Phase 13) adds TLS, a reverse proxy and network
isolation. Each row states the attack, the control, and where it lives.

### 1. IDOR / broken object-level authorization

**Attack:** change a file/folder/grant/link id to one you do not own and read or
mutate it.

**Control:** every service method takes an explicit `actor` and calls
`AccessService.resolve_role(actor, resource)` before doing anything. The lookup is
one recursive-CTE statement per resource type; a `None` role raises `NotFoundError`
(404), never 403. Trashed chains resolve to `None` for non-owners, so trashed ids
cannot be probed either. Public-link routes resolve the token, not the id, and
apply the same "hide what you cannot see" rule.

**Why 404 and not 403:** a 403 confirms the resource exists; the API never gives
that away. Covered by the Phase 4 authz matrix and Phase 8/10 cross-phase tests.

### 2. Upload attacks (malware, oversized bodies, type confusion)

**Attack:** upload malware, a polyglot/SVG that executes in a browser, a body that
exhausts memory, or bytes that claim to be one size and are another.

**Controls:**

- Every completed upload is scanned by ClamAV before the row becomes `done`
  (`Status=quarantined` on an infected verdict, quota released, object deleted).
  A ClamAV outage is retryable — the pipeline never marks a maybe-clean file clean.
- Markup types (`svg`, `html`, `<?xml`) are rejected at `/complete` with
  `422 rejected_type`; the object is deleted and the quota reservation released.
- Declared size must equal the stored size; sha256 of the stored bytes must equal
  the hash recorded at `/complete` (integrity only — **not** dedup).
- Image and PDF decoders are guarded: Pillow's header probe plus
  `MAX_IMAGE_PIXELS`, `CLAMAV_STREAM_MAX_BYTES` before streaming, and a
  `PDF_TEXT_CHAR_CAP` that also keeps the generated tsvector under Postgres's
  1 MB limit.
- JSON bodies are capped at `MAX_REQUEST_BODY_BYTES` (1 MiB) and refused with
  `413 payload_too_large` before being buffered. Upload bytes never traverse the
  API: the client PUTs straight to object storage with a presigned, short-lived
  URL.

### 3. Public-link guessing and revocation races

**Attack:** brute-force `/s/{token}`; keep using a link after it is revoked; use a
link on content the owner cannot see any more.

**Controls:** tokens are 32 random bytes (`secrets.token_urlsafe(32)`), only their
sha256 is stored, comparison is by hash lookup, and the anonymous surface has two
buckets: a coarse per-IP bucket (`PUBLIC_LINK_IP_RATELIMIT_PER_MINUTE`, 120/min)
spent **before** a fine token+IP bucket (`PUBLIC_LINK_RATELIMIT_PER_MINUTE`,
60/min). The coarse bucket matters because the fine one is keyed by token: an
attacker probing distinct tokens would otherwise get a fresh bucket per guess.
Every request re-reads the link and re-resolves visibility (no authz cache,
stateless API), so revocation and permission changes apply on the next request.
`/s/` responses are `Cache-Control: no-store`, `Referrer-Policy: no-referrer`,
`X-Content-Type-Options: nosniff` — including the 404/429 paths that a scanner
probes. Optional argon2 link passwords are verified server-side; the password hash
never leaves the row.

### 4. Account/email enumeration

**Attack:** learn which emails have accounts through registration, login or
share-by-email.

**Controls:** registration returns the same shape whether or not the address is
taken; login returns one generic 401 and equalizes timing for unknown accounts;
share-by-email returns the same 404 for "no such account" and "not your item"
(documented trade-off above: sharing is only usable if a typo is reported as a
non-result). All three surfaces are rate-limited. `docs/SECURITY.md` keeps the
residual risk explicit rather than pretending it is zero.

### 5. Credential stuffing / brute force / spray

**Attack:** guess passwords, or spray many accounts from one IP.

**Controls:** argon2id hashing (cost is the throttle of last resort), atomic Redis
token buckets on register/login/refresh keyed by `sha256(email)+IP`, and — added in
Phase 11 — a coarse per-IP bucket (`AUTH_IP_RATELIMIT_PER_MINUTE`, 120/min) shared
by all three endpoints, so minting new emails does not mint new buckets. Refresh
tokens rotate per use; reuse of a rotated token revokes the whole family. Buckets
fail open on Redis outage (availability over strictness), with argon2 still
bounding the damage, and the event is logged.

### 6. SSRF

**Not applicable as an inbound request-forgery surface:** the API never fetches a
user-supplied URL. The only outbound calls are to Postgres, Redis, object storage
(configured endpoints), ClamAV (configured host) and the OTLP collector (operator
config). Presigned URLs point at the configured storage endpoint; the browser, not
the server, performs the PUT. A future "import from URL" feature would need its own
allowlist and is out of scope.

### 7. Zip bombs / decompression and pixel bombs

**Attack:** a tiny upload that expands into unbounded work or memory.

**Controls:** archive contents are not extracted at all (ClamAV scans the archive
bytes in INSTREAM mode); the EICAR-in-ZIP test is the reference case. Images are
header-probed and rejected before decode above `MAX_IMAGE_PIXELS`; Pillow's own
`MAX_IMAGE_PIXELS` is armed as a decode-time net. PDFs are parsed with a page
iterator and a text cap; the per-task soft/hard time limits bound CPU, and a
worker killed at the hard limit is redelivered rather than silently lost.

### 8. Secret leakage through logs and errors

**Attack:** read tokens, passwords or presigned URLs out of logs, error bodies or
trace attributes.

**Controls:** the error envelope carries a code, a message, an optional
`details` field and the request id — never a stack trace; unexpected exceptions
are logged server-side and returned as a generic 500. `tests/test_hardening.py`
scans every `logger.*(...)` call for secret field names and captures a real
register/login flow, asserting the password and both tokens never appear in the
captured events. Trace instrumentation is configured to capture no HTTP headers
(`http_capture_headers_*` left unset), so `Authorization` and `Cookie` never enter
a span attribute. Log lines carry `request_id` and, when tracing is on,
`trace_id`/`span_id` for correlation without payloads.

### 9. Cross-site and browser-side attacks

**Controls (Phase 11):** global `X-Content-Type-Options: nosniff`,
`X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`,
`Permissions-Policy`, `Cross-Origin-Opener-Policy`,
`Cross-Origin-Resource-Policy`, `X-Permitted-Cross-Domain-Policies: none`,
`Cache-Control: no-store` and a `default-src 'none'; frame-ancestors 'none'`
CSP on **every** response, including errors. The API serves JSON only, so the
strictest CSP is also the correct one; the only exception is the development
Swagger/ReDoc page, which needs its CDN assets and does not exist in production.
`no-store` is deliberate: responses carry per-user metadata, share tokens and
presigned URLs, and no shared cache may keep a copy. HSTS is sent only in
production (TLS is terminated by the reverse proxy; sending it in development
would poison localhost). CORS is an explicit allowlist of methods and headers
with `allow_credentials=False`: auth is Bearer-only, so a hostile origin has no
ambient session to ride.

### 10. Resource exhaustion / abuse of the async pipeline

**Attack:** flood the outbox or the queue, or make one item expensive.

**Controls:** quota is reserved atomically before an upload row exists; upload
sessions expire (`UPLOAD_TTL_SECONDS`) and are reaped by the sweeper; relay
batches are bounded (`RELAY_BATCH_SIZE`); tasks are idempotent and conditional, so
duplicate deliveries are no-ops; per-task soft/hard limits bound runtime and the
broker visibility timeout is strictly larger than the hard limit. Phase 11 adds a
global per-account bucket (`USER_RATELIMIT_PER_MINUTE`, 600/min, keyed by user id
with no IP component so rotating IPs does not mint budget and NAT users are not
punished) spent before the user row is even loaded — an authenticated caller can
no longer turn search or download into a CPU/storage amplification loop. Phase
12's load test is the evidence for where this starts to hurt; Phase 11 exposes the
outbox-lag, queue-depth and job-duration metrics needed to see it coming.

### Residual risks (explicit)

- Share-by-email confirms account existence at the rate limit (trade-off above).
- `audit_log` is kept forever and is not partitioned yet (`docs/SCALING.md`).
- Behind a reverse proxy the rate limiter sees the proxy's IP unless forwarded
  headers are trusted; the Phase 13 deployment keeps the proxy and API in one
  network, runs uvicorn with `--proxy-headers --forwarded-allow-ips=<proxy>`
  and documents the trust boundary.
- Per-account limits are only as strong as the account: an attacker with many
  accounts gets many buckets. Registration is per-IP capped, which is the
  practical bound for a single host; a distributed botnet is out of scope for a
  single-VM deployment.
- There is no email verification, self-service password reset or MFA: adding
  them needs an outbound mail provider (not free/self-hosted here) and is out of
  scope for this project. An address can therefore be registered by someone who
  does not own it; accounts are isolated by design, so the impact is squatting on
  the address, not access to another user's data. Passwords are argon2id-hashed
  with an 8-character floor and the auth surface is rate-limited per email+IP and
  per IP.
- The public link token is in the URL path by design; `Referrer-Policy` and
  `no-store` limit leakage, but a user who pastes a link into a chat app has
  shared the secret itself.

