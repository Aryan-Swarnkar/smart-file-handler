"""Labels browse (Phase 10): GET /labels and GET /labels/{id}/files.

Labels are per-user rows, so ownership IS the access check: an id that
belongs to another account and an id that never existed both return the same
404 (never 403, never an empty page that would confirm the id).

Both listings are keyset-paginated: labels by (name ASC, id ASC), a label's
files newest-first by (created_at DESC, id DESC). Trashed files and files
inside trashed folder subtrees are excluded — browse is the live drive.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainValidationError, NotFoundError
from app.repositories.files import Page, decode_cursor
from app.repositories.labels import (
    LabelCursor,
    LabelPage,
    LabelRepository,
    decode_label_cursor,
)


class LabelService:
    def __init__(self, session: AsyncSession) -> None:
        self._labels = LabelRepository(session)

    async def list_labels(
        self, actor_id: uuid.UUID, *, limit: int, cursor: str | None
    ) -> LabelPage:
        decoded: LabelCursor | None = None
        if cursor:
            try:
                decoded = decode_label_cursor(cursor)
            except (ValueError, UnicodeDecodeError) as exc:
                raise DomainValidationError(
                    "Malformed pagination cursor.", code="bad_cursor"
                ) from exc
        return await self._labels.list_page(
            owner_id=actor_id, limit=limit, cursor=decoded
        )

    async def list_label_files(
        self,
        actor_id: uuid.UUID,
        label_id: uuid.UUID,
        *,
        limit: int,
        cursor: str | None,
    ) -> Page:
        if await self._labels.get_owned_label(label_id, actor_id) is None:
            raise NotFoundError("Resource not found.")
        decoded: tuple[datetime, uuid.UUID] | None = None
        if cursor:
            try:
                decoded = decode_cursor(cursor)
            except (ValueError, UnicodeDecodeError) as exc:
                raise DomainValidationError(
                    "Malformed pagination cursor.", code="bad_cursor"
                ) from exc
        return await self._labels.list_files_page(
            actor_id=actor_id,
            label_id=label_id,
            limit=limit,
            cursor=decoded,
        )
