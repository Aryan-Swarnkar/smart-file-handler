"""Trash listing + permanent-purge queries (Phase 10).

A row is a *top-level trashed item* when its own ``deleted_at`` is set and no
folder on its ancestor chain is trashed. Trash flags only the top-level item,
so a file inside a trashed folder is still ``deleted_at IS NULL``; listing
those would expose entries that cannot be restored individually and that the
folder already represents.

ALL trash SQL lives here. The purge worker owns the batch loop; this module
only provides the atomic primitives (conditional DELETE ... RETURNING), so a
worker restart between batches resumes at the next row with no bookkeeping.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime
from typing import Literal, NamedTuple

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

TrashItemType = Literal["folder", "file"]


class TrashItem(NamedTuple):
    """One row of GET /trash. `name` unifies folder.name / file.original_name;
    `size_bytes` and `kind` are file-only."""

    item_type: str
    id: uuid.UUID
    name: str
    parent_id: uuid.UUID | None
    owner_id: uuid.UUID
    size_bytes: int | None
    kind: str | None
    deleted_at: datetime
    created_at: datetime


class TrashPage(NamedTuple):
    items: list[TrashItem]
    next_cursor: str | None


class TrashCursor(NamedTuple):
    """Keyset position in (deleted_at DESC, item_type DESC, id DESC). The item
    type is part of the order because folders and files share one timeline."""

    deleted_at: datetime
    item_type: str
    item_id: uuid.UUID


class PurgedFile(NamedTuple):
    """A file row removed by a purge batch: enough to release quota and ask
    the relay for the matching object delete. `status` matters because a
    quarantined row released its reservation when it was quarantined — the
    purge must not release the same bytes a second time."""

    file_id: uuid.UUID
    user_id: uuid.UUID
    size_bytes: int
    storage_key: str
    status: str


# Seeds = every explicitly trashed folder. `descendants` = everything BELOW a
# seed (a nested trashed folder is part of its ancestor's trash, not a
# top-level entry of its own). `trashed_all` = the union used to hide files
# that live anywhere inside a trashed subtree.
_TRASHED_CTE = """
WITH RECURSIVE seeds AS (
    SELECT f.id
    FROM folders f
    WHERE f.deleted_at IS NOT NULL
),
descendants AS (
    SELECT c.id
    FROM folders c
    JOIN seeds s ON c.parent_id = s.id
  UNION ALL
    SELECT c.id
    FROM folders c
    JOIN descendants d ON c.parent_id = d.id
),
trashed_all AS (
    SELECT id FROM seeds
  UNION
    SELECT id FROM descendants
)
"""


_TRASH_LIST_SQL = (
    _TRASHED_CTE
    + """
SELECT * FROM (
    SELECT
        'folder'::text AS item_type,
        f.id,
        f.name,
        f.parent_id,
        f.owner_id,
        NULL::bigint AS size_bytes,
        NULL::text AS kind,
        f.deleted_at,
        f.created_at
    FROM folders f
    WHERE f.owner_id = :owner_id
      AND f.deleted_at IS NOT NULL
      AND f.id NOT IN (SELECT id FROM descendants)
    UNION ALL
    SELECT
        'file'::text,
        fi.id,
        fi.original_name,
        fi.folder_id,
        fi.user_id,
        fi.size_bytes,
        fi.kind::text,
        fi.deleted_at,
        fi.created_at
    FROM files fi
    WHERE fi.user_id = :owner_id
      AND fi.deleted_at IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM trashed_all t WHERE t.id = fi.folder_id
      )
) AS items
WHERE (
    CAST(:cursor_deleted AS timestamptz) IS NULL
    OR (deleted_at, item_type, id) < (
        CAST(:cursor_deleted AS timestamptz),
        CAST(:cursor_type AS text),
        CAST(:cursor_id AS uuid)
    )
)
ORDER BY deleted_at DESC, item_type DESC, id DESC
LIMIT :limit
"""
)


_EXPIRED_TRASH_SQL = (
    _TRASHED_CTE
    + """
SELECT item_type, id, owner_id FROM (
    SELECT
        'folder'::text AS item_type,
        f.id,
        f.owner_id,
        f.deleted_at
    FROM folders f
    WHERE f.deleted_at IS NOT NULL
      AND f.id NOT IN (SELECT id FROM descendants)
    UNION ALL
    SELECT
        'file'::text,
        fi.id,
        fi.user_id,
        fi.deleted_at
    FROM files fi
    WHERE fi.deleted_at IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM trashed_all t WHERE t.id = fi.folder_id
      )
) AS items
WHERE deleted_at < now() - make_interval(days => CAST(:retention_days AS integer))
ORDER BY deleted_at ASC, item_type ASC, id ASC
LIMIT :limit
"""
)


def encode_trash_cursor(
    deleted_at: datetime, item_type: str, item_id: uuid.UUID
) -> str:
    raw = f"t:{deleted_at.isoformat()}|{item_type}|{item_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_trash_cursor(cursor: str) -> TrashCursor:
    """Raises ValueError on garbage/tampered/foreign cursors — the service
    maps that to 422 bad_cursor."""
    padded = cursor + "=" * (-len(cursor) % 4)
    raw = base64.urlsafe_b64decode(padded.encode()).decode()
    head, _, id_part = raw.rpartition("|")
    head, _, type_part = head.rpartition("|")
    prefix, _, deleted_iso = head.partition(":")
    if prefix != "t":
        raise ValueError("not a trash cursor")
    if type_part not in ("folder", "file"):
        raise ValueError("unknown trash item type")
    return TrashCursor(
        deleted_at=datetime.fromisoformat(deleted_iso),
        item_type=type_part,
        item_id=uuid.UUID(id_part),
    )


def _to_item(r: RowMapping) -> TrashItem:
    return TrashItem(
        item_type=r["item_type"],
        id=r["id"],
        name=r["name"],
        parent_id=r["parent_id"],
        owner_id=r["owner_id"],
        size_bytes=r["size_bytes"],
        kind=r["kind"],
        deleted_at=r["deleted_at"],
        created_at=r["created_at"],
    )


class TrashRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # --- trash-state serialization --------------------------------------------

    async def lock_trash_item(self, item_id: uuid.UUID) -> None:
        """Serialize trash-state changes for ONE item until the transaction ends.

        Every trash/restore/purge path reads before it writes (the audit
        dedupe and the `has_unpublished_event` check); two overlapping
        requests for the same item would each write an audit row (or a purge
        event) for one user action. The advisory lock (same 64-bit derivation
        as the folder-move lock, so a collision only serializes two unrelated
        requests) makes every later request observe the winner's committed
        state and turn into its documented no-op.
        """
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": int.from_bytes(item_id.bytes[:8], "big", signed=True)},
        )

    # --- listing --------------------------------------------------------------

    async def list_page(
        self,
        *,
        owner_id: uuid.UUID,
        limit: int,
        cursor: TrashCursor | None,
    ) -> TrashPage:
        params: dict[str, object] = {
            "owner_id": owner_id,
            "cursor_deleted": cursor.deleted_at if cursor else None,
            "cursor_type": cursor.item_type if cursor else None,
            "cursor_id": cursor.item_id if cursor else None,
            "limit": limit + 1,
        }
        rows = (
            (await self._session.execute(text(_TRASH_LIST_SQL), params))
            .mappings()
            .all()
        )
        has_more = len(rows) > limit
        items = [_to_item(row) for row in rows[:limit]]
        next_cursor: str | None = None
        if has_more and items:
            last = items[-1]
            next_cursor = encode_trash_cursor(
                last.deleted_at, last.item_type, last.id
            )
        return TrashPage(items=items, next_cursor=next_cursor)

    async def is_top_level_trashed_folder(
        self, folder_id: uuid.UUID, owner_id: uuid.UUID
    ) -> bool:
        stmt = text(
            _TRASHED_CTE
            + """
SELECT EXISTS (
    SELECT 1 FROM folders f
    WHERE f.id = :folder_id
      AND f.owner_id = :owner_id
      AND f.deleted_at IS NOT NULL
      AND f.id NOT IN (SELECT id FROM descendants)
)
"""
        )
        return bool(
            (
                await self._session.execute(
                    stmt, {"folder_id": folder_id, "owner_id": owner_id}
                )
            ).scalar_one()
        )

    async def is_top_level_trashed_file(
        self, file_id: uuid.UUID, owner_id: uuid.UUID
    ) -> bool:
        stmt = text(
            _TRASHED_CTE
            + """
SELECT EXISTS (
    SELECT 1 FROM files fi
    WHERE fi.id = :file_id
      AND fi.user_id = :owner_id
      AND fi.deleted_at IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM trashed_all t WHERE t.id = fi.folder_id
      )
)
"""
        )
        return bool(
            (
                await self._session.execute(
                    stmt, {"file_id": file_id, "owner_id": owner_id}
                )
            ).scalar_one()
        )

    # --- retention sweep ------------------------------------------------------

    async def select_expired_trash(
        self, *, retention_days: int, limit: int
    ) -> list[tuple[str, uuid.UUID, uuid.UUID]]:
        """Top-level trashed items older than the retention window, oldest
        first. Returns (item_type, item_id, owner_id)."""
        rows = (
            await self._session.execute(
                text(_EXPIRED_TRASH_SQL),
                {"retention_days": retention_days, "limit": limit},
            )
        ).all()
        return [(r.item_type, r.id, r.owner_id) for r in rows]

    # --- purge primitives -----------------------------------------------------
    # Every DELETE is conditional on the trash flag, so a restore that wins a
    # race turns the purge into a no-op instead of destroying live data.

    async def lock_trashed_folder(self, folder_id: uuid.UUID) -> bool:
        """Row-lock the purge root and confirm it is still trashed. The lock
        is held for the whole batch transaction: a concurrent restore waits,
        then sees the batch's effect (and can no longer revive a partially
        purged subtree)."""
        row = (
            await self._session.execute(
                text(
                    "SELECT deleted_at FROM folders WHERE id = :folder_id "
                    "FOR UPDATE"
                ),
                {"folder_id": folder_id},
            )
        ).first()
        return row is not None and row.deleted_at is not None

    async def delete_files_in_subtree_batch(
        self, *, folder_id: uuid.UUID, limit: int
    ) -> list[PurgedFile]:
        """Delete one batch of files anywhere in the folder's subtree and
        return what the caller must account for. LIMIT lives in a subquery
        because PostgreSQL's DELETE has no LIMIT clause."""
        sql = """
WITH RECURSIVE sub AS (
    SELECT id FROM folders WHERE id = :folder_id
  UNION ALL
    SELECT c.id
    FROM folders c
    JOIN sub s ON c.parent_id = s.id
)
DELETE FROM files
WHERE id IN (
    SELECT fi.id
    FROM files fi
    WHERE fi.folder_id IN (SELECT id FROM sub)
    ORDER BY fi.created_at ASC, fi.id ASC
    LIMIT :limit
)
RETURNING id, user_id, size_bytes, storage_key, status::text AS status
"""
        rows = (
            await self._session.execute(
                text(sql), {"folder_id": folder_id, "limit": limit}
            )
        ).all()
        return [
            PurgedFile(
                file_id=r.id,
                user_id=r.user_id,
                size_bytes=r.size_bytes,
                storage_key=r.storage_key,
                status=r.status,
            )
            for r in rows
        ]

    async def delete_file_if_trashed(self, file_id: uuid.UUID) -> PurgedFile | None:
        row = (
            await self._session.execute(
                text(
                    "DELETE FROM files "
                    "WHERE id = :file_id AND deleted_at IS NOT NULL "
                    "RETURNING id, user_id, size_bytes, storage_key, "
                    "status::text AS status"
                ),
                {"file_id": file_id},
            )
        ).first()
        if row is None:
            return None
        return PurgedFile(
            file_id=row.id,
            user_id=row.user_id,
            size_bytes=row.size_bytes,
            storage_key=row.storage_key,
            status=row.status,
        )

    async def delete_folder_row(self, folder_id: uuid.UUID) -> bool:
        """Remove the purge root LAST (descendant folders go with it through
        ON DELETE CASCADE). Conditional on the trash flag: a restored folder
        survives."""
        result = (
            await self._session.execute(
                text(
                    "DELETE FROM folders "
                    "WHERE id = :folder_id AND deleted_at IS NOT NULL "
                    "RETURNING id"
                ),
                {"folder_id": folder_id},
            )
        ).first()
        return result is not None
