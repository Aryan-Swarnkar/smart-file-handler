"""Search queries (Phase 9) — full-text + fuzzy name, scoped to the actor.

ONE statement does visibility, filtering, ranking and keyset pagination:

- ``trashed``  every trashed folder AND its descendants (trash flags only the
  top-level item, so a file inside a trashed folder is still ``deleted_at IS
  NULL`` — it must not be searchable for anyone, owner included).
- ``access``   the folders a grant makes visible: seeds are the actor's folder
  grants (skipping trashed subtrees), then a depth-capped descent. This is
  *set* reasoning, not per-row ancestor walks: the granted subtree is computed
  once and probed with ``IN``, which is what keeps a 100k-file search inside
  the GIN indexes instead of re-running a recursive CTE per candidate
  (docs/adr/0002-search.md has the plans).
- ``granted_files``  the actor's direct file grants.
- ``scope``     the ``folder_id`` filter's subtree (empty when not requested).

Match is ``search_vector @@ websearch_to_tsquery('english', q)`` OR a trigram
hit on the name. ``websearch_to_tsquery`` never raises on user input (unlike
``to_tsquery``). The trigram arm requires 3+ characters and uses the ``%``
operator (the only form the ``gin_trgm_ops`` index supports) plus an explicit
``similarity > 0.3`` floor, so the cutoff cannot drift with a session setting.

Ranking: ``ts_rank_cd`` first, similarity second, then ``(created_at, id)`` so
the ORDER BY is total. The cursor carries all four components; the keyset
predicate lives in the outer SELECT because PostgreSQL lets aliases appear in
ORDER BY but not in WHERE.

Phase 9. Read-only.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.folders import MAX_TREE_DEPTH

# A typo needs at least one full trigram; shorter input would match almost
# everything by prefix similarity, which is noise, not a typo catch.
TRIGRAM_MIN_CHARS = 3
# Mirrors pg_trgm's default `%` threshold; stated explicitly so the behavior
# does not depend on whatever a pooled session last set.
TRIGRAM_MIN_SIMILARITY = 0.3


class SearchRow(NamedTuple):
    """One hit: display metadata + the rank that produced its position.
    `sim` is read for the keyset but never surfaced."""

    id: uuid.UUID
    name: str
    kind: str | None
    mime_type: str
    size_bytes: int
    folder_id: uuid.UUID | None
    created_at: datetime
    rank: float
    sim: float


class SearchPage(NamedTuple):
    items: list[SearchRow]
    next_cursor: str | None


class SearchCursor(NamedTuple):
    """Keyset position in the (rank DESC, sim DESC, created_at DESC, id DESC)
    ordering. All four are needed: ranks tie constantly (every document with
    the same term frequency), and one document can carry both name and text
    hits."""

    rank: float
    sim: float
    created_at: datetime
    item_id: uuid.UUID


def encode_search_cursor(
    rank: float, sim: float, created_at: datetime, item_id: uuid.UUID
) -> str:
    raw = f"s:{rank!r}|{sim!r}|{created_at.isoformat()}|{item_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_search_cursor(cursor: str) -> SearchCursor:
    """Raises ValueError on garbage/tampered/foreign cursors — the service
    maps that to 422 bad_cursor."""
    padded = cursor + "=" * (-len(cursor) % 4)
    raw = base64.urlsafe_b64decode(padded.encode()).decode()
    head, _, id_part = raw.rpartition("|")
    head, _, created_iso = head.rpartition("|")
    head, _, sim_part = head.rpartition("|")
    prefix, _, rank_part = head.partition(":")
    if prefix != "s":
        raise ValueError("not a search cursor")
    return SearchCursor(
        rank=float(rank_part),
        sim=float(sim_part),
        created_at=datetime.fromisoformat(created_iso),
        item_id=uuid.UUID(id_part),
    )


_SEARCH_SQL = """
WITH RECURSIVE trashed AS (
    SELECT f.id
    FROM folders f
    WHERE f.deleted_at IS NOT NULL
  UNION
    SELECT c.id
    FROM folders c
    JOIN trashed t ON c.parent_id = t.id
),
access AS (
    SELECT p.folder_id AS id, 1 AS depth
    FROM permissions p
    WHERE p.grantee_id = :actor_id
      AND p.folder_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM trashed t WHERE t.id = p.folder_id)
  UNION ALL
    SELECT c.id, a.depth + 1
    FROM folders c
    JOIN access a ON c.parent_id = a.id
    WHERE a.depth < :max_depth
      AND NOT EXISTS (SELECT 1 FROM trashed t WHERE t.id = c.id)
),
granted_files AS (
    SELECT p.file_id AS id
    FROM permissions p
    WHERE p.grantee_id = :actor_id AND p.file_id IS NOT NULL
),
scope AS (
    SELECT CAST(:folder_id AS uuid) AS id
    WHERE CAST(:folder_id AS uuid) IS NOT NULL
  UNION ALL
    SELECT c.id
    FROM folders c
    JOIN scope s ON c.parent_id = s.id
    WHERE NOT EXISTS (SELECT 1 FROM trashed t WHERE t.id = c.id)
)
SELECT * FROM (
    SELECT
        fi.id,
        fi.original_name AS name,
        fi.kind::text AS kind,
        fi.mime_type,
        fi.size_bytes,
        fi.folder_id,
        fi.created_at,
        CASE WHEN CAST(:no_query AS boolean) THEN 0::float8
             WHEN fi.search_vector
                  @@ websearch_to_tsquery('english', CAST(:q AS text))
             THEN ts_rank_cd(
                 fi.search_vector,
                 websearch_to_tsquery('english', CAST(:q AS text))
             )::float8
             ELSE 0::float8
        END AS rank,
        CASE WHEN CAST(:no_query AS boolean) THEN 0::float8
             ELSE similarity(fi.original_name, CAST(:q AS text))::float8
        END AS sim
    FROM files fi
    WHERE fi.deleted_at IS NULL
      AND fi.status <> 'quarantined'
      AND NOT EXISTS (SELECT 1 FROM trashed t WHERE t.id = fi.folder_id)
      AND (
          fi.user_id = :actor_id
          OR fi.id IN (SELECT id FROM granted_files)
          OR fi.folder_id IN (SELECT id FROM access)
      )
      AND (
          CAST(:kind AS text) IS NULL
          OR fi.kind::text = CAST(:kind AS text)
      )
      AND (
          CAST(:label_id AS uuid) IS NULL
          OR EXISTS (
              SELECT 1 FROM file_labels fl
              WHERE fl.file_id = fi.id
                AND fl.label_id = CAST(:label_id AS uuid)
          )
      )
      AND (
          CAST(:folder_id AS uuid) IS NULL
          OR fi.folder_id IN (SELECT id FROM scope)
      )
      AND (
          CAST(:no_query AS boolean)
          OR fi.search_vector @@ websearch_to_tsquery('english', CAST(:q AS text))
          OR (
              CAST(:use_trgm AS boolean)
              AND fi.original_name % CAST(:q AS text)
              AND similarity(fi.original_name, CAST(:q AS text)) > :min_similarity
          )
      )
) AS hits
WHERE (
    CAST(:cursor_rank AS float8) IS NULL
    OR (rank, sim, created_at, id) < (
        CAST(:cursor_rank AS float8),
        CAST(:cursor_sim AS float8),
        CAST(:cursor_created AS timestamptz),
        CAST(:cursor_id AS uuid)
    )
)
ORDER BY rank DESC, sim DESC, created_at DESC, id DESC
LIMIT :limit
"""


class SearchRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def search(
        self,
        *,
        actor_id: uuid.UUID,
        term: str,
        kind: str | None,
        label_id: uuid.UUID | None,
        folder_id: uuid.UUID | None,
        limit: int,
        cursor: SearchCursor | None,
    ) -> SearchPage:
        """One page of hits. `term` may be empty (filter-only browse) — then
        `no_query` tells the statement to skip the match predicate and the
        rank computation entirely."""
        no_query = term == ""
        params: dict[str, Any] = {
            "actor_id": actor_id,
            "max_depth": MAX_TREE_DEPTH,
            "q": term,
            "no_query": no_query,
            "use_trgm": len(term) >= TRIGRAM_MIN_CHARS,
            "min_similarity": TRIGRAM_MIN_SIMILARITY,
            "kind": kind,
            "label_id": label_id,
            "folder_id": folder_id,
            "cursor_rank": cursor.rank if cursor else None,
            "cursor_sim": cursor.sim if cursor else None,
            "cursor_created": cursor.created_at if cursor else None,
            "cursor_id": cursor.item_id if cursor else None,
            "limit": limit + 1,  # +1 detects "there is another page"
        }
        rows = (
            (await self._session.execute(text(_SEARCH_SQL), params))
            .mappings()
            .all()
        )
        items = [
            SearchRow(
                id=row["id"],
                name=row["name"],
                kind=row["kind"],
                mime_type=row["mime_type"],
                size_bytes=row["size_bytes"],
                folder_id=row["folder_id"],
                created_at=row["created_at"],
                rank=row["rank"],
                sim=row["sim"],
            )
            for row in rows[:limit]
        ]
        next_cursor = (
            encode_search_cursor(
                items[-1].rank, items[-1].sim, items[-1].created_at, items[-1].id
            )
            if len(rows) > limit
            else None
        )
        return SearchPage(items=items, next_cursor=next_cursor)
