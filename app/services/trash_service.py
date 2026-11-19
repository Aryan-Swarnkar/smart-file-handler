"""Trash listing + permanent-delete requests (Phase 10).

The request path NEVER deletes bytes or file rows in bulk: deleting a folder
with thousands of files would hold locks for the whole response and could not
resume after a crash. Instead:

- GET  /trash                    lists the caller's top-level trashed items.
- DELETE /trash/file/{id}         records a `file.purge` outbox event.
- DELETE /trash/folder/{id}       records a `folder.purge` outbox event.

The relay sends the event to the worker, whose batched purge (500 files per
transaction) deletes rows, releases quota and writes `storage.delete`
events. Requests are idempotent: while an unpublished purge event exists the
second request is a no-op (no duplicate event, no duplicate audit row).

Audit rows are written in the SAME transaction as the event they announce.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainValidationError, NotFoundError
from app.core.logging import get_logger
from app.repositories.outbox import OutboxRepository
from app.repositories.trash import (
    TrashCursor,
    TrashItemType,
    TrashPage,
    TrashRepository,
    decode_trash_cursor,
)
from app.services.audit_service import AuditService

logger = get_logger(__name__)


class TrashService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._trash = TrashRepository(session)
        self._outbox = OutboxRepository(session)
        self._audit = AuditService(session)

    async def list_trash(
        self, actor_id: uuid.UUID, *, limit: int, cursor: str | None
    ) -> TrashPage:
        decoded: TrashCursor | None = None
        if cursor:
            try:
                decoded = decode_trash_cursor(cursor)
            except (ValueError, UnicodeDecodeError) as exc:
                raise DomainValidationError(
                    "Malformed pagination cursor.", code="bad_cursor"
                ) from exc
        return await self._trash.list_page(
            owner_id=actor_id, limit=limit, cursor=decoded
        )

    async def purge(
        self,
        actor_id: uuid.UUID,
        item_type: TrashItemType,
        item_id: uuid.UUID,
    ) -> None:
        """Ask the worker to permanently remove one top-level trashed item.

        Ownership, existence and "top-level trashed" collapse into the same
        404 — a stranger must not learn the item exists, and a nested item
        (inside a trashed ancestor) cannot be purged on its own.
        """
        # Serialize concurrent requests for the SAME item before the
        # read-then-insert idempotency check (two parallel DELETEs would
        # otherwise each write an event + audit row for one user action).
        await self._trash.lock_trash_item(item_id)
        if item_type == "folder":
            allowed = await self._trash.is_top_level_trashed_folder(
                item_id, actor_id
            )
        else:
            allowed = await self._trash.is_top_level_trashed_file(item_id, actor_id)
        if not allowed:
            raise NotFoundError("Resource not found.")

        event_type = f"{item_type}.purge"
        already = await self._outbox.has_unpublished_event(
            event_type=event_type,
            folder_id=item_id if item_type == "folder" else None,
            file_id=item_id if item_type == "file" else None,
        )
        if already:
            await self._session.rollback()
            return

        payload = {
            f"{item_type}_id": str(item_id),
            "owner_id": str(actor_id),
        }
        await self._outbox.insert_event(event_type=event_type, payload=payload)
        await self._audit.record(
            actor_id,
            f"{item_type}.purged",
            {f"{item_type}_id": str(item_id)},
        )
        await self._session.commit()
        logger.info(
            "trash_purge_requested",
            actor_id=str(actor_id),
            item_type=item_type,
            item_id=str(item_id),
        )
