# ADR 0002: Search — one statement, set-based visibility, four-part keyset

- **Status:** accepted (Phase 9)
- **Context:** `GET /search?q=&kind=&label=&folder_id=` must combine tsvector
  full-text (name + `extracted_text`) with `pg_trgm` fuzzy name matching,
  restrict results to what the actor can open (owned ∪ direct file grant ∪
  inside a granted folder subtree), exclude the trashed and the quarantined,
  rank by relevance, and paginate without OFFSET (project rule 6). The
  authorization rule is AccessService's (Phase 4/8); search must express the
  same rule without walking ancestors per candidate row, or a 100k-file query
  becomes thousands of recursive CTEs.

## Decision

One SQL statement (`app/repositories/search.py`) does everything: four CTEs
for visibility/scope, one match predicate, one total ORDER BY, one keyset
predicate.

| CTE | Purpose |
|---|---|
| `trashed` | every trashed folder **and its descendants**. Trash flags only the top-level item, so a file inside a trashed folder still has `deleted_at IS NULL` — it must not be searchable, not even for its owner. |
| `access` | the folder subtree a grant makes visible: seeds are the actor's folder grants (minus trashed ones), then a depth-capped (20) descent. Computed **once** per query and probed with `IN`, instead of re-running an ancestor walk per candidate file. |
| `granted_files` | the actor's direct file grants. |
| `scope` | the `folder_id` filter's subtree (empty when no filter was given). |

The match predicate is

```sql
fi.search_vector @@ websearch_to_tsquery('english', :q)
OR (:use_trgm AND fi.original_name % :q
    AND similarity(fi.original_name, :q) > 0.3)
```

and the ordering is `rank DESC, sim DESC, created_at DESC, id DESC`, where
`rank` is `ts_rank_cd` (zero for trigram-only rows and for filter-only browse)
and `sim` is `similarity(name, q)`. The cursor carries all four components;
the keyset predicate lives in the outer SELECT because PostgreSQL allows
aliases in `ORDER BY` but not in `WHERE`.

Deliberate choices, each with a reason:

- **`websearch_to_tsquery`, not `to_tsquery`/`plainto_tsquery`.** It is the only
  variant that never raises on raw user input (quotes, `&`, `!`, stray
  operators) — a search box must not be able to 500 the endpoint.
- **`ts_rank_cd` rather than `ts_rank`.** Same function family; cover density
  rewards matches whose terms sit close together, which is what a user means
  by "better match" for filenames. The spec says "rank by ts_rank"; this is
  the documented variant of it, confirmed with the user in Phase 9.
- **Trigram arm gated at 3 characters and `similarity > 0.3`.** Shorter input
  matches nearly every name by prefix, which is noise rather than typo
  recovery. `%` is used because it is the only form `gin_trgm_ops` supports;
  the explicit `similarity(...) > 0.3` floor means the cutoff cannot drift
  with a session `pg_trgm.similarity_threshold`.
- **`rank` computed only for rows that actually match the tsquery**
  (`CASE WHEN search_vector @@ tsquery THEN ts_rank_cd(...) ELSE 0 END`).
  `ts_rank_cd` is the single most expensive expression in the statement and
  trigram-only rows would compute it for nothing — the value is identical.
- **Quarantined excluded from search; every other status stays.** A hit is a
  pointer, not a download: `GET /files/{id}` still applies its own status
  rules, so listing a `pending_upload`/`failed` row leaks nothing. A
  quarantined row is different — it must not be discoverable by name at all.
- **No `ts_headline`, no presigned URL, no blob metadata.** Highlighting is a
  second full scan of every match's text, and the payload would still need a
  fresh authorization decision per URL. Metadata only; the UI follows up with
  `GET /files/{id}`.
- **`q` is optional only when a filter is present** (422 `empty_query`
  otherwise), so the endpoint can never be used as "list me the whole drive"
  with a different route guard than `/files`.

## Measured plans

Seeded dataset, `backups/phase9_seed.py` (throwaway, gitignored, deleted
afterwards): **100,000 files / 566 folders / 2 synthetic accounts**, one
`viewer` grant on a top folder that covers ~20 % of the tree, a 37-word
vocabulary (deliberately dense: every common term matches thousands of rows),
5 % of non-null texts carrying a rare token, `done` files plus 0.5 %
`quarantined`. `ANALYZE` is run before measuring. Host: 16 GB Windows dev box,
PostgreSQL 16 in Docker on local disk — absolute times are indicative, the
plan *shape* is the point.

### A. Owner, selective full-text (`photosynthesis`, 675 matches) — 122 ms

```
Limit  (cost=5102.11..5102.17 rows=21 width=138) (actual time=121.551..121.571 rows=21 loops=1)
  CTE trashed
    ->  Recursive Union ... (actual time=0.130..0.134 rows=0)
  CTE access
    ->  Recursive Union ... (never executed)          <-- actor owns everything, no grants
  CTE scope
    ->  Recursive Union ... (never executed)          <-- no folder_id filter
  ->  Sort  (cost=4454.77..4455.60 rows=332)
        Sort Key: (CASE WHEN (fi.search_vector @@ '''photosynthesi'''::tsquery)
                        THEN (ts_rank_cd(...))::double precision ELSE '0'::double precision END) DESC,
                  ((similarity((fi.original_name)::text, 'photosynthesis'::text))::double precision) DESC,
                  fi.created_at DESC, fi.id DESC
        Sort Method: top-N heapsort  Memory: 31kB
        ->  Hash Anti Join  (cost=2301.05..4445.82 rows=332) (actual time=11.932..119.898 rows=671)
              Hash Cond: (fi.folder_id = t.id)          <-- trashed-folder exclusion
              ->  Bitmap Heap Scan on files fi  (cost=2294.20..4422.03) (actual time=11.703..68.056 rows=671)
                    Recheck Cond: ((search_vector @@ '''photosynthesi'''::tsquery)
                                   OR ((original_name)::text % 'photosynthesis'::text))
                    Filter: ((deleted_at IS NULL) AND (status <> 'quarantined'::file_status)
                             AND ((user_id = '...'::uuid) OR (hashed SubPlan 4) OR (hashed SubPlan 5))
                             AND (...))
                    ->  BitmapOr
                          ->  Bitmap Index Scan on ix_files_search_vector
                                Index Cond: (search_vector @@ '''photosynthesi'''::tsquery)
                                (actual time=2.880..2.880 rows=675)
                          ->  Bitmap Index Scan on ix_files_name_trgm
                                Index Cond: ((original_name)::text % 'photosynthesis'::text)
                                (actual time=7.572..7.573 rows=5536)
                    SubPlan 4  ->  Seq Scan on permissions p_1   (granted_files)
                    SubPlan 5  ->  CTE Scan on access            (granted subtrees)
Planning Time: 1.225 ms
Execution Time: 122.073 ms
```

Both GIN indexes are used, the two access subplans are hashed once, and the
`trashed` CTE is a 10-buffer hash anti-join — no per-row ancestor walk.

### B/C. Typo recovery (trigram only): `quartrly` → 57 matches, 67 ms

```
        ->  Bitmap Heap Scan on files fi  (actual time=13.924..65.380 rows=57)
              Recheck Cond: ((search_vector @@ '''quartr'''::tsquery) OR ((original_name)::text % 'quartrly'::text))
              Rows Removed by Index Recheck: 5447
              ->  BitmapOr
                    ->  Bitmap Index Scan on ix_files_search_vector (actual time=4.067..4.069 rows=0)
                    ->  Bitmap Index Scan on ix_files_name_trgm     (actual time=7.781..7.781 rows=5513)
Execution Time: 67.235 ms
```

The FTS arm contributes **0** rows (the misspelling is not a token), the
trigram arm nominates 5,513 candidates, the recheck + `similarity > 0.3` floor
cut them to 57, and every survivor ranks 0.0 — exactly the "typo catch, below
real hits" behaviour the tests pin.

### D. Dense two-word query (`quarterly invoice`, 14,152 matches) — 1.6 s

```
Limit  (cost=13366.61..13366.67 rows=21 width=138) (actual time=1614.918..1614.942 rows=21)
  ->  Sort  (cost=12719.27..12728.09 rows=3530) (actual time=1614.915..1614.921 rows=21)
        Sort Key: (CASE WHEN ... THEN ts_rank_cd(...) ... END) DESC, similarity(...) DESC,
                  fi.created_at DESC, fi.id DESC
        Sort Method: top-N heapsort  Memory: 31kB
        ->  Hash Anti Join  (cost=2391.56..12624.10 rows=3530) (actual time=36.810..1594.915 rows=14152)
              ->  Bitmap Heap Scan on files fi  (cost=2384.70..12437.44 rows=6987) (actual time=36.321..189.181 rows=14152)
                    Recheck Cond: ((search_vector @@ '''quarter'' & ''invoic'''::tsquery)
                                   OR ((original_name)::text % 'quarterly invoice'::text))
                    Rows Removed by Index Recheck: 8866
                    Heap Blocks: exact=5638
                    ->  BitmapOr
                          ->  Bitmap Index Scan on ix_files_search_vector (actual time=16.860..16.861 rows=13614)
                          ->  Bitmap Index Scan on ix_files_name_trgm     (actual time=16.641..16.641 rows=11023)
Execution Time: 1615.834 ms
```

The access path is *not* the problem: both GIN scans together take 33 ms and
the heap fetch 189 ms. The remaining ~1.4 s is `ts_rank_cd` + `similarity`
evaluated for all 14 k matches plus the top-N sort — the unavoidable shape of
"order 14 k rows by relevance".

At this selectivity the planner is also entitled to pick a seq scan instead;
on the identical dataset an earlier run chose
`Seq Scan on files fi (cost=2.12..8694.35 rows=7444) (actual time=0.291..559.556 rows=14152)`
and finished in 1,761 ms. Either plan is within ~10 % here, which is the point
of including this case: it is a pathological density (the synthetic vocabulary
is 37 words, so "quarterly invoice" appears in one file out of seven), and even
there the endpoint answers in under two seconds. A real drive's term
distribution is far sparser — case A is the typical shape.

### E. Grantee (no owned files, one folder grant) — 450 ms

```
  CTE access
    ->  Recursive Union  (actual time=0.151..0.605 rows=20)
          ->  Hash Right Anti Join ... Seq Scan on permissions p
                Filter: ((folder_id IS NOT NULL) AND (grantee_id = '...'))
          ->  Hash Right Anti Join ... rows=10 loops=2          <-- the granted subtree
        ->  Seq Scan on files fi  (actual time=0.522..176.088 rows=2958)
Execution Time: 450.455 ms
```

20 accessible folders resolve in 0.6 ms; the scan then rejects the 79 % of
matches that sit outside the grant. The grantee's visibility comes from the
same three-way predicate the rest of the app uses, evaluated as a set.

### F. Keyset depth (dense query, 10 pages × 1,000 rows) — flat

```
page 1: 1001 rows in 2003 ms      page 6: 1001 rows in 3102 ms
page 2: 1001 rows in 2750 ms      page 7: 1001 rows in 2459 ms
page 3: 1001 rows in 2830 ms      page 8: 1001 rows in 2844 ms
page 4: 1001 rows in 2680 ms      page 9: 1001 rows in 2608 ms
page 5: 1001 rows in 3053 ms      page 10: 1001 rows in 2255 ms
```

No growth with depth, and no OFFSET anywhere. Note *why* it is flat rather
than falling: a rank-ordered keyset cannot skip the ranking pass — the cursor
removes already-returned rows, but every page still ranks all matches to find
the next 1,000. Keyset here buys correctness (stable ties, no re-scan drift
under inserts) and constant memory, not a cheaper first step.

## Known limits / future work

1. **The GIN indexes are global, not user-scoped.** A query that matches many
   users' files pays for fetching them and then filters on `user_id`/grants.
   With one 100k-file account this never shows; with thousands of tenants it
   would. The fix, if Phase 12 load shows it, is a `btree_gin` composite
   `(user_id, search_vector)` or a partial index per large tenant — a schema
   change to discuss then, not now.
2. **Ranking cost is proportional to the match set, not the page size** (see
   F). Acceptable at 100k rows; if a dense corpus needs more, the next lever is
   capping candidates per arm (e.g. trigram arm limited to `LIMIT 500` in a
   subquery) rather than a different ordering.
3. **No typo arm on `extracted_text`.** `pg_trgm` on 200k-char documents is
   expensive and the payload has no snippet to show, so text matches are
   exact-token only. Documented, not accidental.
4. The `trashed` CTE assumes trash flags only the top-level item (Phase 10
   keeps that invariant); if a future restore/purge path sets `deleted_at` on
   descendants too, the CTE stays correct but does more work.

## References

- Implementation: `app/repositories/search.py` (statement + cursor),
  `app/services/search_service.py` (validation/404s), `app/api/routers/search.py`
- Indexes: `ix_files_search_vector` (GIN tsvector), `ix_files_name_trgm`
  (GIN `gin_trgm_ops`), `ix_files_user_created_id`, `ix_files_user_folder_created`
  — `app/db/models/file.py`, `alembic/versions/20261115_v3_initial.py`
- Tests: `tests/search/test_search_visibility.py`, `tests/search/test_search_query.py`
- Spec: PHASE 9 prompt (docs/SPEC.md), §10 flow 5
