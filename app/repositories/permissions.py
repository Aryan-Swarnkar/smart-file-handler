"""Direct permission (viewer | editor) queries on files and folders.

ALL permission SQL lives here. Phase 4 needs the write path (the authz
matrix plants grants directly — grant/revocation ENDPOINTS are Phase 8);
the read side of authorization lives in the resolve queries (folders.py /
files.py), which join permissions inside the ancestor-chain CTE.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime
from typing import Literal, NamedTuple

from sqlalchemy import select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Permission, PermissionRole, User
from app.repositories.folders import MAX_TREE_DEPTH

SharedSort = Literal["name", "created_at"]
SharedItemType = Literal["file", "folder"]


class GrantRow(NamedTuple):
    permission_id: uuid.UUID
    grantee_id: uuid.UUID
    email: str
    role: PermissionRole
    created_at: datetime


class GrantPage(NamedTuple):
    items: list[GrantRow]
    next_cursor: str | None


class GrantCursor(NamedTuple):
    """Keyset position in the "who is this shared with" listing."""

    email: str
    permission_id: uuid.UUID


class SharedItem(NamedTuple):
    """One row of GET /shared-with-me: a DIRECT grant on a file or folder."""

    item_type: str  # "file" | "folder"
    item_id: uuid.UUID
    name: str
    role: PermissionRole
    owner_id: uuid.UUID
    owner_email: str
    created_at: datetime
    shared_at: datetime


class SharedPage(NamedTuple):
    items: list[SharedItem]
    next_cursor: str | None


class SharedCursor(NamedTuple):
    """Keyset position; exactly one of name/created_at is set (matches the
    requested sort) and item_type/item_id is the stable tie-break."""

    name: str | None
    created_at: datetime | None
    item_type: str
    item_id: uuid.UUID


# --- Phase 8 cursors -------------------------------------------------------------
# Payload "e:<email>|<grant_id>" for the grant listing, and
# "n:<name>|<type>|<id>" / "c:<iso8601>|<type>|<id>" for shared-with-me.
# Same rpartition trick as folders.py so names/emails containing "|" survive.


def encode_grant_cursor(email: str, permission_id: uuid.UUID) -> str:
    raw = f"e:{email}|{permission_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_grant_cursor(cursor: str) -> GrantCursor:
    padded = cursor + "=" * (-len(cursor) % 4)
    raw = base64.urlsafe_b64decode(padded.encode()).decode()
    head, _, id_part = raw.rpartition("|")
    prefix, _, email = head.partition(":")
    if prefix != "e":
        raise ValueError("not a grant cursor")
    return GrantCursor(email=email, permission_id=uuid.UUID(id_part))


def encode_shared_cursor(
    sort: SharedSort, value: str, item_type: str, item_id: uuid.UUID
) -> str:
    raw = f"{'n' if sort == 'name' else 'c'}:{value}|{item_type}|{item_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_shared_cursor(cursor: str, sort: SharedSort) -> SharedCursor:
    """Raises ValueError on garbage/tampered/sort-mismatched cursors."""
    padded = cursor + "=" * (-len(cursor) % 4)
    raw = base64.urlsafe_b64decode(padded.encode()).decode()
    head, _, id_part = raw.rpartition("|")
    head, _, item_type = head.rpartition("|")
    prefix, _, value = head.partition(":")
    item_id = uuid.UUID(id_part)
    if item_type not in ("file", "folder"):
        raise ValueError("unknown item type in cursor")
    if sort == "name" and prefix == "n":
        return SharedCursor(
            name=value,
            created_at=None,
            item_type=item_type,
            item_id=item_id,
        )
    if sort == "created_at" and prefix == "c":
        return SharedCursor(
            name=None,
            created_at=datetime.fromisoformat(value),
            item_type=item_type,
            item_id=item_id,
        )
    raise ValueError("cursor does not match the requested sort")


# The granted-target set, the ancestor chains of every granted target (one CTE
# evaluation for the whole page), the trashed set, then the live rows joined to
# the owner's email. The outer SELECT exists so the keyset predicate can use
# the computed aliases (PostgreSQL allows aliases in ORDER BY, not in WHERE).
_SHARED_ITEMS_SQL = """
WITH RECURSIVE granted AS (
    SELECT
        p.id AS permission_id,
        p.role::text AS role,
        p.created_at AS shared_at,
        CASE WHEN p.folder_id IS NOT NULL THEN 'folder' ELSE 'file' END
            AS item_type,
        COALESCE(p.folder_id, p.file_id) AS item_id,
        CASE WHEN p.folder_id IS NOT NULL THEN p.folder_id ELSE f.folder_id END
            AS top_folder_id
    FROM permissions p
    LEFT JOIN files f ON f.id = p.file_id
    WHERE p.grantee_id = :actor_id
),
chain AS (
    SELECT g.permission_id, g.top_folder_id AS folder_id, 1 AS depth
    FROM granted g
    WHERE g.top_folder_id IS NOT NULL
  UNION ALL
    SELECT c.permission_id, fo.parent_id, c.depth + 1
    FROM folders fo
    JOIN chain c ON fo.id = c.folder_id
    WHERE c.depth < :max_depth AND fo.parent_id IS NOT NULL
),
trashed AS (
    SELECT DISTINCT c.permission_id
    FROM chain c
    JOIN folders fo ON fo.id = c.folder_id
    WHERE fo.deleted_at IS NOT NULL
)
SELECT * FROM (
    SELECT
        g.item_type,
        g.item_id,
        g.role,
        g.shared_at,
        CASE WHEN g.item_type = 'folder' THEN fo.name ELSE fi.original_name END
            AS name,
        CASE WHEN g.item_type = 'folder' THEN fo.owner_id ELSE fi.user_id END
            AS owner_id,
        CASE WHEN g.item_type = 'folder' THEN fo.created_at ELSE fi.created_at END
            AS item_created_at,
        u.email AS owner_email
    FROM granted g
    LEFT JOIN folders fo ON g.item_type = 'folder' AND fo.id = g.item_id
    LEFT JOIN files fi ON g.item_type = 'file' AND fi.id = g.item_id
    JOIN users u ON u.id =
        (CASE WHEN g.item_type = 'folder' THEN fo.owner_id ELSE fi.user_id END)
    WHERE g.permission_id NOT IN (SELECT permission_id FROM trashed)
      AND (
          (g.item_type = 'folder' AND fo.id IS NOT NULL AND fo.deleted_at IS NULL)
          OR
          (g.item_type = 'file' AND fi.id IS NOT NULL AND fi.deleted_at IS NULL
              AND fi.status <> 'quarantined')
      )
) AS items
"""


class PermissionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_grant(
        self,
        *,
        grantee_id: uuid.UUID,
        role: PermissionRole,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
        granted_by_id: uuid.UUID | None = None,
    ) -> Permission:
        """Insert one grant row (flush, not commit — the caller owns the
        transaction). Exactly one target must be set; the DB CHECK
        ck_permissions_exactly_one_target is the backstop."""
        grant = Permission(
            grantee_id=grantee_id,
            role=role,
            folder_id=folder_id,
            file_id=file_id,
            granted_by_id=granted_by_id,
        )
        self._session.add(grant)
        await self._session.flush()
        return grant

    # --- Phase 8: grant management + shared-with-me ----------------------------

    async def get_grant(
        self,
        *,
        grantee_id: uuid.UUID,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
    ) -> Permission | None:
        """The one grant (grantee, target) — the unique constraints make the
        scalar exact. Callers must pass exactly one target id."""
        stmt = select(Permission).where(Permission.grantee_id == grantee_id)
        if folder_id is not None:
            stmt = stmt.where(Permission.folder_id == folder_id)
        else:
            stmt = stmt.where(Permission.file_id == file_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def delete_grant(self, grant: Permission) -> None:
        await self._session.delete(grant)

    async def list_grants_page(
        self,
        *,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
        limit: int,
        cursor: GrantCursor | None,
    ) -> GrantPage:
        """Who is this target shared with, keyset by grantee email."""
        conditions = (
            [Permission.folder_id == folder_id]
            if folder_id is not None
            else [Permission.file_id == file_id]
        )
        if cursor is not None:
            conditions.append(
                tuple_(User.email, Permission.id)
                > tuple_(cursor.email, cursor.permission_id)
            )
        stmt = (
            select(
                Permission.id,
                Permission.grantee_id,
                User.email,
                Permission.role,
                Permission.created_at,
            )
            .join(User, User.id == Permission.grantee_id)
            .where(*conditions)
            .order_by(User.email.asc(), Permission.id.asc())
            .limit(limit + 1)
        )
        rows = (await self._session.execute(stmt)).all()
        has_more = len(rows) > limit
        items = [
            GrantRow(
                permission_id=row.id,
                grantee_id=row.grantee_id,
                email=row.email,
                role=row.role,
                created_at=row.created_at,
            )
            for row in rows[:limit]
        ]
        next_cursor = None
        if has_more and items:
            last = items[-1]
            next_cursor = encode_grant_cursor(last.email, last.permission_id)
        return GrantPage(items=items, next_cursor=next_cursor)

    async def shared_with_me_page(
        self,
        *,
        actor_id: uuid.UUID,
        sort: SharedSort,
        limit: int,
        cursor: SharedCursor | None,
    ) -> SharedPage:
        """Items the actor received a DIRECT grant on (file grants and folder
        grants). Inherited descendants are NOT separate rows — they appear
        under their shared root when browsed, exactly like the authz rule.

        Trashed-chain filter: a granted target whose self-or-ancestor chain
        carries deleted_at is invisible (AccessService's rule applied in bulk).
        Quarantined files are hidden for the same reason their detail 404s.
        Both filters run inside the CTE so a page is never padded with rows
        the actor would immediately 404 on.
        """
        if sort == "name":
            order = "items.name ASC, items.item_type ASC, items.item_id ASC"
            seek = """
WHERE (items.name, items.item_type, items.item_id)
      > (:cursor_value, :cursor_type, :cursor_id)
"""
        else:
            order = (
                "items.item_created_at DESC, items.item_type DESC, "
                "items.item_id DESC"
            )
            seek = """
WHERE (items.item_created_at, items.item_type, items.item_id)
      < (:cursor_ts, :cursor_type, :cursor_id)
"""
        params: dict[str, object] = {
            "actor_id": actor_id,
            "max_depth": MAX_TREE_DEPTH,
            "limit": limit + 1,
        }
        if cursor is None:
            seek = ""
        elif sort == "name":
            params |= {
                "cursor_value": cursor.name,
                "cursor_type": cursor.item_type,
                "cursor_id": cursor.item_id,
            }
        else:
            params |= {
                "cursor_ts": cursor.created_at,
                "cursor_type": cursor.item_type,
                "cursor_id": cursor.item_id,
            }
        rows = (
            await self._session.execute(
                text(_SHARED_ITEMS_SQL + seek + f"ORDER BY {order} LIMIT :limit"),
                params,
            )
        ).all()
        has_more = len(rows) > limit
        items = [
            SharedItem(
                item_type=row.item_type,
                item_id=row.item_id,
                name=row.name,
                role=PermissionRole(row.role),
                owner_id=row.owner_id,
                owner_email=row.owner_email,
                created_at=row.item_created_at,
                shared_at=row.shared_at,
            )
            for row in rows[:limit]
        ]
        next_cursor = None
        if has_more and items:
            last = items[-1]
            value = last.name if sort == "name" else last.created_at.isoformat()
            next_cursor = encode_shared_cursor(
                sort, value, last.item_type, last.item_id
            )
        return SharedPage(items=items, next_cursor=next_cursor)
