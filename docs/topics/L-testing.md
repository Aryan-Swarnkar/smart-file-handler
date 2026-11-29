# L — Testing

The suite is the reason phases could be built one at a time without a regression
budget. It is organised by *what could break*, not by file count.

## The layers

| Layer | Location | What it proves |
|---|---|---|
| Smoke | `tests/test_smoke.py` | the app boots, `/healthz` and `/readyz` answer, error envelope shape |
| Auth | `tests/test_auth.py`, `test_rate_limit.py` | register/login/refresh/logout, token rotation, lockout, limiter scopes |
| Schema | `tests/test_schema_constraints.py` | FKs, `ON DELETE` behaviour, uniques, enum values — asserted against the migrated database |
| Authz matrix | `tests/authz_matrix/` | the full role × resource × operation grid, 404-not-403, depth cap, moves, pagination |
| Upload flow | `tests/test_files.py`, `test_upload_flow.py`, `test_quota.py` | init/complete races, idempotency replay, quota, markup rejection, pending cap |
| Sharing | `tests/authz_matrix/test_grants_*.py`, `test_public_links*.py` | grant lifecycle, link expiry/password/revocation, anonymous surface |
| Search | `tests/search/` | ranking, fuzzy match, visibility scoping |
| Failure injection | `tests/failure_injection/` | clamd down, broker down, duplicate delivery, sweeper reaping, purge resilience |
| Hardening | `tests/test_hardening.py`, `test_public_surface.py` | body cap, error envelope, header precedence, metrics, no secrets in logs |
| Concurrency/offload | `tests/test_security_offload.py`, `test_admission.py` | argon2 bulkhead, admission 503, pool timeout → 503 |

## Real dependencies, no mocks of the things that break

The suite runs against the **real** compose services: PostgreSQL on 5433, Redis
on 6379, SeaweedFS on 9000. Mocks are reserved for things that are genuinely
external or too slow to drive (clamd's verdict in the stub path, the CLIP model,
the clock where a test needs it).

Why: almost every bug this project actually had was at a boundary — a
transaction that did not commit, an enum value PostgreSQL rejected, a `NULL`
that a Python `Optional` hid. Mocking those boundaries would have hidden exactly
the bugs worth finding.

Two details that matter:

- `DATABASE_URL` uses `127.0.0.1`, never `localhost`. On this host `localhost`
  resolves to `::1` first while Docker publishes on IPv4, so every fresh
  connection paid a ~2 s fallback — ~50 minutes over a full run.
- Redis uses db 15 with a per-run namespace, so rate-limit counters from a
  previous run cannot make the next one flaky.

## Isolation from the live dev stack

pytest shares the dev database with the running compose stack (relay, worker,
beat). Without a gate, the live relay would publish the outbox rows a test just
wrote and the assertions would race a real consumer.

The gate is the pipeline pause: `tests/conftest.py` holds the session-level
advisory lock (`app/workers/pause.py`) for the duration of each test. The relay
and the beat sweep probe that lock and skip their cycle while it is held. The
lock wait is bounded and the fixture fails loudly rather than hanging, because a
test suite that hangs is indistinguishable from a dead API.

## Determinism rules

- Every test creates its own users and data; nothing depends on seeded rows or
  on execution order.
- `ML_STUB=1` makes the ML stages deterministic (fixed labels, EICAR-only
  infection) without loading a model.
- Time-dependent tests inject the clock or use the configured TTLs rather than
  `sleep`ing for real durations.
- The advisory-lock fixture and the bounded waits mean a flaky test fails in
  seconds, with a message, instead of blocking the run.

## Running it

```powershell
uv run pytest            # full suite, ~10 min
uv run pytest -x -q      # stop at the first failure
uv run ruff check .
uv run mypy app
uv run alembic check     # model/migration drift
```

Rules from `AGENTS.md`: run the suite **twice** before declaring a phase done
(flakes hide on the first run), and re-run it after any change to fixtures or
shared helpers.

## Load testing is a separate harness

`loadtest/` is not part of pytest. It runs against a disposable database and its
own containers, so it can push 1 000 users without touching the dev stack or the
browser session. It also hosts the targeted benches (`depth`, `sweep`,
`workers`, `authbench`) and the stress/spike/soak profiles. Results and the
optimisation log are in [`loadtest/REPORT.md`](../../loadtest/REPORT.md).

The distinction matters: pytest answers "is it correct?", the load harness
answers "what happens at 1 000 users?". The second question found bugs the first
could not — a synchronous argon2 hash, a login path holding a pooled connection
while it waited, and an unbounded request queue. All three were invisible to
unit tests and obvious within minutes of real load.
