# ADR 0003: folder access checks stay an adjacency list + recursive CTE

- **Status:** accepted (Phase 12, benchmarked)
- **Context:** ADR 0001 chose an adjacency list with a recursive CTE and a
  depth cap of 20, and deferred the closure-table question to a benchmark.
  Every read, write, search and public-link request resolves access by walking
  a folder's ancestors until it finds ownership or a grant, so the cost of that
  walk is the single most repeated query in the product.
- **Question:** does the recursive walk grow badly enough with depth to justify
  a closure table (one row per ancestor/descendant pair, maintained on every
  move)?

## Method

`loadtest/seed.py` builds a 20-level chain under one owner's root and grants a
**different user** `viewer` on level 1, so every read at depth D makes the
access check walk the full ancestor path as an *inherited* grant (not the
owner's short path).

`loadtest/access_depth.py` logs in as that viewer and issues
`GET /folders/{id}` at a paced 6 req/s (the API's global per-account bucket is
600/min; unpaced loops would measure the limiter). 20 warm-up requests per
depth, then 300 measured samples per depth, sequentially, on the load stack
(preset S, 1 000 users / 10 000 files).

## Results (300 samples per depth)

| Depth | p50 ms | p95 ms | max ms | mean ms |
|---:|---:|---:|---:|---:|
| 1 | 30.16 | 61.48 | 103.97 | 34.47 |
| 5 | 28.45 | 68.44 | 128.25 | 34.44 |
| 10 | 23.62 | 68.41 | 119.10 | 30.59 |
| 20 | 24.57 | 66.67 | 103.57 | 30.09 |

The curve is **flat**: doubling the walk from 1 to 20 levels changes p50 by
less than 7 ms and p95 not at all within noise. The walk is a short chain of
primary-key lookups (at most 20 rows), not a scan; PostgreSQL resolves it in
microseconds, and the request is dominated by auth, rate limiting and JSON.

## Decision

**No closure table.** Keep the adjacency list, the recursive CTE and the
depth cap of 20.

Reasons:

1. No measured read win at the maximum depth the product allows.
2. A closure table costs a write on every folder create/move (O(depth) rows),
   inside the same advisory-locked transaction that already protects against
   cycles - more lock time on the hottest write path.
3. It doubles folder-related storage and adds a second source of truth that
   can drift; the recursive CTE cannot drift.
4. The depth cap is a product rule, so the worst case is bounded by design.

## Consequences

- Revisit only if the depth cap is raised, or if a future benchmark shows the
  walk dominating at depths above 20.
- The cap is enforced in `AccessService`/folder move and covered by
  `tests/authz_matrix/test_depth_cap.py`.
- Benchmark command and dataset are committed, so the decision is reproducible:
  `.\loadtest\run.ps1 depth -Preset s`.
