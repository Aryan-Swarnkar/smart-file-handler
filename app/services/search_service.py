"""Search orchestration (Phase 9): validate, authorize, delegate.

The repository owns every SQL statement; this module only decides what the
caller is allowed to ask for. Two filters are *resources*, not text, so they
follow the project's access rule: a folder the actor cannot reach and a label
the actor does not own are both 404 — never an empty page (that would confirm
the id exists) and never 403.

Visibility itself is not resolved per file here: the statement's predicate
(owner OR direct file grant OR granted-folder subtree) is the same rule
AccessService applies, expressed as sets so it stays index-friendly. No
decisions are cached — a revoked grant disappears on the next query.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainValidationError, NotFoundError
from app.repositories.labels import LabelRepository
from app.repositories.search import (
    SearchCursor,
    SearchPage,
    SearchRepository,
    decode_search_cursor,
)
from app.services.access_service import AccessService


class SearchService:
    def __init__(self, session: AsyncSession) -> None:
        self._repo = SearchRepository(session)
        self._labels = LabelRepository(session)
        self._access = AccessService(session)

    async def search(
        self,
        actor_id: uuid.UUID,
        *,
        q: str | None,
        kind: str | None,
        label_id: uuid.UUID | None,
        folder_id: uuid.UUID | None,
        limit: int,
        cursor: str | None,
    ) -> SearchPage:
        term = (q or "").strip()
        if not term and kind is None and label_id is None and folder_id is None:
            raise DomainValidationError(
                "Provide a search term or at least one filter "
                "(kind, label, folder_id).",
                code="empty_query",
            )

        if label_id is not None and await self._labels.get_owned_label(
            label_id, actor_id
        ) is None:
            raise NotFoundError("Resource not found.")

        if folder_id is not None and await self._access.resolve_folder_role(
            actor_id, folder_id
        ) is None:
            raise NotFoundError("Resource not found.")

        decoded: SearchCursor | None = None
        if cursor:
            try:
                decoded = decode_search_cursor(cursor)
            except (ValueError, UnicodeDecodeError) as exc:
                raise DomainValidationError(
                    "Malformed pagination cursor.", code="bad_cursor"
                ) from exc

        return await self._repo.search(
            actor_id=actor_id,
            term=term,
            kind=kind,
            label_id=label_id,
            folder_id=folder_id,
            limit=limit,
            cursor=decoded,
        )
