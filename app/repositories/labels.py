"""Label + file_labels queries.

ALL label SQL lives here. Labels are PER-USER (`uq_labels_user_id_name_kind`):
two users both processing a dog photo get two separate label rows, so label
names never leak across accounts and "files by label" is a per-user join.

get_or_create uses INSERT ... ON CONFLICT DO NOTHING + re-select (not
select-then-insert): two files of the same user processing concurrently can
race on the same new label name, and the constraint — not an app check —
referees that race.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import delete, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import File, FileLabel, Label, LabelKind
from app.repositories.files import Page, encode_cursor

# Files whose folder chain is trashed (trash flags only the top item) stay
# out of label counts and label browse (Phase 10).
_TRASHED_FOLDERS_CTE = """
WITH RECURSIVE trashed AS (
    SELECT f.id
    FROM folders f
    WHERE f.deleted_at IS NOT NULL
  UNION ALL
    SELECT c.id
    FROM folders c
    JOIN trashed t ON c.parent_id = t.id
)
"""


class LabelRow(NamedTuple):
    id: uuid.UUID
    name: str
    kind: str
    file_count: int


class LabelPage(NamedTuple):
    items: list[LabelRow]
    next_cursor: str | None


class LabelCursor(NamedTuple):
    """Keyset position in the (name ASC, id ASC) label listing."""

    name: str
    label_id: uuid.UUID


def encode_label_cursor(name: str, label_id: uuid.UUID) -> str:
    raw = f"l:{name}|{label_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_label_cursor(cursor: str) -> LabelCursor:
    padded = cursor + "=" * (-len(cursor) % 4)
    raw = base64.urlsafe_b64decode(padded.encode()).decode()
    head, _, id_part = raw.rpartition("|")
    prefix, _, name = head.partition(":")
    if prefix != "l":
        raise ValueError("not a label cursor")
    return LabelCursor(name=name, label_id=uuid.UUID(id_part))



class LabelEntry(NamedTuple):
    """One label to attach to a file: (name, kind, confidence)."""

    name: str
    kind: LabelKind
    confidence: float


class LabelRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_or_create(
        self, *, user_id: uuid.UUID, entries: list[LabelEntry]
    ) -> dict[tuple[str, LabelKind], uuid.UUID]:
        """Existing-or-new label ids for (name, kind) pairs of ONE user.
        Caller commits; rows flushed here. Duplicate (name, kind) pairs in
        `entries` collapse to one label row (the first confidence wins in the
        caller's replace list)."""
        if not entries:
            return {}
        wanted = {(e.name, e.kind) for e in entries}

        existing = (
            await self._session.execute(
                select(Label.id, Label.name, Label.kind).where(
                    Label.user_id == user_id,
                    Label.name.in_({name for name, _ in wanted}),
                    Label.kind.in_({kind for _, kind in wanted}),
                )
            )
        ).all()
        resolved: dict[tuple[str, LabelKind], uuid.UUID] = {
            (name, kind): id for id, name, kind in existing
        }

        missing = [pair for pair in wanted if pair not in resolved]
        if missing:
            # ON CONFLICT DO NOTHING: a concurrent transaction may have
            # created the label after our SELECT — the constraint decides.
            await self._session.execute(
                pg_insert(Label)
                .values(
                    [
                        {"user_id": user_id, "name": name, "kind": kind}
                        for name, kind in missing
                    ]
                )
                .on_conflict_do_nothing(
                    index_elements=["user_id", "name", "kind"]
                )
            )
            # Re-select (covers the rows the conflict skipped AND the new ones).
            fresh = (
                await self._session.execute(
                    select(Label.id, Label.name, Label.kind).where(
                        Label.user_id == user_id,
                        Label.name.in_({name for name, _ in missing}),
                        Label.kind.in_({kind for _, kind in missing}),
                    )
                )
            ).all()
            resolved.update({(name, kind): id for id, name, kind in fresh})
        return resolved

    async def get_owned_label(
        self, label_id: uuid.UUID, owner_id: uuid.UUID
    ) -> Label | None:
        """Filter lookup for search: a label is usable only by the account
        that owns it. Labels never leak across users (they are per-user rows),
        so "someone else's label id" and "no such label" must be the same
        404 at the API edge."""
        stmt = select(Label).where(Label.id == label_id, Label.user_id == owner_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def replace_file_labels(
        self,
        *,
        file_id: uuid.UUID,
        entries: list[tuple[uuid.UUID, float]],
    ) -> int:
        """One file's label set = exactly `entries`: wipe + bulk insert.
        Runs in the caller's transaction (idempotent under reprocessing —
        the same labels produce the same final set). Returns rows written."""
        await self._session.execute(delete(FileLabel).where(FileLabel.file_id == file_id))
        if not entries:
            return 0
        await self._session.execute(
            insert(FileLabel),
            [
                {"file_id": file_id, "label_id": label_id, "confidence": confidence}
                for label_id, confidence in entries
            ],
        )
        return len(entries)

    # --- browse (Phase 10) ----------------------------------------------------

    async def list_page(
        self,
        *,
        owner_id: uuid.UUID,
        limit: int,
        cursor: LabelCursor | None,
    ) -> LabelPage:
        """The owner's labels, name ASC, each with the count of LIVE files
        carrying it. Labels are per-user rows, so the ownership predicate is
        the whole access check."""
        sql = (
            _TRASHED_FOLDERS_CTE
            + """
SELECT
    l.id,
    l.name,
    l.kind::text AS kind,
    (
        SELECT count(*)
        FROM file_labels fl
        JOIN files fi ON fi.id = fl.file_id
        WHERE fl.label_id = l.id
          AND fi.deleted_at IS NULL
          AND (
              fi.folder_id IS NULL
              OR NOT EXISTS (
                  SELECT 1 FROM trashed t WHERE t.id = fi.folder_id
              )
          )
    ) AS file_count
FROM labels l
WHERE l.user_id = :owner_id
  AND (
      CAST(:cursor_name AS text) IS NULL
      OR (l.name, l.id) > (CAST(:cursor_name AS text), CAST(:cursor_id AS uuid))
  )
ORDER BY l.name ASC, l.id ASC
LIMIT :limit
"""
        )
        rows = (
            (
                await self._session.execute(
                    text(sql),
                    {
                        "owner_id": owner_id,
                        "cursor_name": cursor.name if cursor else None,
                        "cursor_id": cursor.label_id if cursor else None,
                        "limit": limit + 1,
                    },
                )
            )
            .mappings()
            .all()
        )
        has_more = len(rows) > limit
        items = [
            LabelRow(id=r["id"], name=r["name"], kind=r["kind"], file_count=r["file_count"])
            for r in rows[:limit]
        ]
        next_cursor = (
            encode_label_cursor(items[-1].name, items[-1].id) if has_more else None
        )
        return LabelPage(items=items, next_cursor=next_cursor)

    async def list_files_page(
        self,
        *,
        actor_id: uuid.UUID,
        label_id: uuid.UUID,
        limit: int,
        cursor: tuple[datetime, uuid.UUID] | None,
    ) -> Page:
        """Newest-first live files carrying one label. The label's ownership
        is checked by the service; the user_id predicate keeps the SQL safe
        on its own (labels attach only to their owner's files)."""
        sql = (
            _TRASHED_FOLDERS_CTE
            + """
SELECT fi.* FROM files fi
WHERE fi.user_id = :actor_id
  AND fi.deleted_at IS NULL
  AND (
      fi.folder_id IS NULL
      OR NOT EXISTS (SELECT 1 FROM trashed t WHERE t.id = fi.folder_id)
  )
  AND EXISTS (
      SELECT 1 FROM file_labels fl
      WHERE fl.file_id = fi.id AND fl.label_id = :label_id
  )
  AND (
      CAST(:cursor_created AS timestamptz) IS NULL
      OR (fi.created_at, fi.id) < (
          CAST(:cursor_created AS timestamptz),
          CAST(:cursor_id AS uuid)
      )
  )
ORDER BY fi.created_at DESC, fi.id DESC
LIMIT :limit
"""
        )
        rows = (
            (
                await self._session.execute(
                    select(File).from_statement(text(sql)),
                    {
                        "actor_id": actor_id,
                        "label_id": label_id,
                        "cursor_created": cursor[0] if cursor else None,
                        "cursor_id": cursor[1] if cursor else None,
                        "limit": limit + 1,
                    },
                )
            )
            .scalars()
            .all()
        )
        has_more = len(rows) > limit
        items: list[File] = list(rows[:limit])
        next_cursor = (
            encode_cursor(items[-1].created_at, items[-1].id) if has_more else None
        )
        return Page(items=items, next_cursor=next_cursor)

