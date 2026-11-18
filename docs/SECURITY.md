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
