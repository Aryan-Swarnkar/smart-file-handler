"""Public share-link queries.

Token sha256 lookup, expiry checks, folder-descendant scoping via CTE.
ALL link SQL lives here. Model lands in Phase 2; routes in Phase 8.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime
from typing import Any, NamedTuple, cast

from sqlalchemy import func, select, text, tuple_, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ShareLink
from app.repositories.files import encode_cursor


class LinkPage(NamedTuple):
    items: list[ShareLink]
    next_cursor: str | None


class EntryRow(NamedTuple):
    """One child of a folder in the anonymous tree view: a folder OR a file."""

    item_type: str  # "folder" | "file"
    item_id: uuid.UUID
    name: str
    created_at: datetime
    mime_type: str | None
    size_bytes: int | None
    kind: str | None
    status: str | None


class EntryPage(NamedTuple):
    items: list[EntryRow]
    next_cursor: str | None


class EntryCursor(NamedTuple):
    name: str
    item_type: str
    item_id: uuid.UUID


# Children of one folder, folders and files interleaved, live rows only.
# Anonymous visibility is stricter than the owner's listing (Phase 8.5): a
# public link only surfaces files the pipeline can actually serve, so
# quarantined (unsafe), pending_upload (no verified bytes yet, presigned URL
# would 404 at S3) and failed (permanently broken) are all hidden.
_CHILDREN_SQL = """
SELECT * FROM (
    SELECT
        'folder' AS item_type,
        f.id AS item_id,
        f.name AS name,
        f.created_at AS created_at,
        NULL::text AS mime_type,
        NULL::bigint AS size_bytes,
        NULL::text AS kind,
        NULL::text AS status
    FROM folders f
    WHERE f.parent_id = :folder_id AND f.deleted_at IS NULL
  UNION ALL
    SELECT
        'file',
        fi.id,
        fi.original_name,
        fi.created_at,
        fi.mime_type,
        fi.size_bytes,
        fi.kind::text,
        fi.status::text
    FROM files fi
    WHERE fi.folder_id = :folder_id
      AND fi.deleted_at IS NULL
      AND fi.status NOT IN ('quarantined', 'pending_upload', 'failed')
) AS entries
"""


def encode_entry_cursor(name: str, item_type: str, item_id: uuid.UUID) -> str:
    raw = f"n:{name}|{item_type}|{item_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_entry_cursor(cursor: str) -> EntryCursor:
    padded = cursor + "=" * (-len(cursor) % 4)
    raw = base64.urlsafe_b64decode(padded.encode()).decode()
    head, _, id_part = raw.rpartition("|")
    head, _, item_type = head.rpartition("|")
    prefix, _, name = head.partition(":")
    if prefix != "n" or item_type not in ("file", "folder"):
        raise ValueError("not an entry cursor")
    return EntryCursor(
        name=name, item_type=item_type, item_id=uuid.UUID(id_part)
    )


class ShareLinkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        created_by_id: uuid.UUID,
        token_hash: str,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
        password_hash: str | None = None,
        expires_at: datetime | None = None,
        allow_download: bool = True,
    ) -> ShareLink:
        """Insert one link (flush, not commit — the service owns the tx so the
        link and its audit row land together)."""
        link = ShareLink(
            created_by_id=created_by_id,
            token_hash=token_hash,
            folder_id=folder_id,
            file_id=file_id,
            password_hash=password_hash,
            expires_at=expires_at,
            allow_download=allow_download,
        )
        self._session.add(link)
        await self._session.flush()
        return link

    async def get_by_token_hash(self, token_hash: str) -> ShareLink | None:
        """The anonymous lookup path (unique index on token_hash)."""
        stmt = select(ShareLink).where(ShareLink.token_hash == token_hash)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_by_id(self, link_id: uuid.UUID) -> ShareLink | None:
        return await self._session.get(ShareLink, link_id)

    async def list_page(
        self,
        *,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
        limit: int,
        cursor: tuple[datetime, uuid.UUID] | None,
    ) -> LinkPage:
        """Links on one target, newest first (revoked ones stay visible so the
        owner can see what was revoked and when)."""
        conditions = (
            [ShareLink.folder_id == folder_id]
            if folder_id is not None
            else [ShareLink.file_id == file_id]
        )
        if cursor is not None:
            conditions.append(
                tuple_(ShareLink.created_at, ShareLink.id)
                < tuple_(cursor[0], cursor[1])
            )
        stmt = (
            select(ShareLink)
            .where(*conditions)
            .order_by(ShareLink.created_at.desc(), ShareLink.id.desc())
            .limit(limit + 1)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        has_more = len(rows) > limit
        items = list(rows[:limit])
        next_cursor = None
        if has_more and items:
            last = items[-1]
            next_cursor = encode_cursor(last.created_at, last.id)
        return LinkPage(items=items, next_cursor=next_cursor)

    async def revoke(self, link_id: uuid.UUID) -> int:
        """Conditional revoke: one transition per link, ever. rowcount is the
        referee — a concurrent double-revoke writes one audit row, not two.
        Server clock (now()) so host skew never decides validity."""
        result = await self._session.execute(
            update(ShareLink)
            .where(ShareLink.id == link_id, ShareLink.revoked_at.is_(None))
            .values(revoked_at=func.now())
        )
        return int(cast(CursorResult[Any], result).rowcount or 0)

    async def list_tree_children(
        self,
        *,
        folder_id: uuid.UUID,
        limit: int,
        cursor: EntryCursor | None,
    ) -> EntryPage:
        """Anonymous folder browse inside a link: folders + files, name ASC,
        keyset-paginated. Callers have already proven the folder is inside the
        link's scope."""
        seek = ""
        params: dict[str, object] = {"folder_id": folder_id, "limit": limit + 1}
        if cursor is not None:
            seek = """
WHERE (entries.name, entries.item_type, entries.item_id)
      > (:cursor_name, :cursor_type, :cursor_id)
"""
            params |= {
                "cursor_name": cursor.name,
                "cursor_type": cursor.item_type,
                "cursor_id": cursor.item_id,
            }
        rows = (
            await self._session.execute(
                text(
                    _CHILDREN_SQL
                    + seek
                    + "ORDER BY entries.name ASC, entries.item_type ASC, "
                    "entries.item_id ASC LIMIT :limit"
                ),
                params,
            )
        ).all()
        has_more = len(rows) > limit
        items = [
            EntryRow(
                item_type=row.item_type,
                item_id=row.item_id,
                name=row.name,
                created_at=row.created_at,
                mime_type=row.mime_type,
                size_bytes=row.size_bytes,
                kind=row.kind,
                status=row.status,
            )
            for row in rows[:limit]
        ]
        next_cursor = None
        if has_more and items:
            last = items[-1]
            next_cursor = encode_entry_cursor(
                last.name, last.item_type, last.item_id
            )
        return EntryPage(items=items, next_cursor=next_cursor)
