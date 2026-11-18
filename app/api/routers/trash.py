"""Trash API (Phase 10): list, restore happens on the item routes, permanent
delete is requested here.

HTTP shapes only. Listing is owner-scoped and shows top-level items only;
DELETE records an outbox purge event (202) — the worker removes bytes in
idempotent batches, never inside the request. Repeated DELETE calls are
idempotent while the event is unpublished.
"""

from __future__ import annotations

import uuid
from typing import Annotated, cast

from fastapi import APIRouter, Query, Response, status

from app.api.deps import CurrentUser, TrashApi
from app.schemas.trash import TrashItemOut, TrashItemTypeLiteral, TrashPageOut

router = APIRouter(prefix="/trash", tags=["trash"])


@router.get(
    "",
    response_model=TrashPageOut,
    summary="Top-level trashed items (keyset pagination)",
)
async def list_trash(
    user: CurrentUser,
    service: TrashApi,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
) -> TrashPageOut:
    page = await service.list_trash(user.id, limit=limit, cursor=cursor)
    return TrashPageOut(
        items=[
            TrashItemOut(
                type=cast(TrashItemTypeLiteral, row.item_type),
                id=row.id,
                name=row.name,
                parent_id=row.parent_id,
                size_bytes=row.size_bytes,
                kind=row.kind,
                deleted_at=row.deleted_at,
                created_at=row.created_at,
            )
            for row in page.items
        ],
        next_cursor=page.next_cursor,
    )


@router.delete(
    "/{item_type}/{item_id}",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Permanently delete a trashed item (worker purge, idempotent)",
)
async def purge_trash_item(
    item_type: TrashItemTypeLiteral,
    item_id: uuid.UUID,
    user: CurrentUser,
    service: TrashApi,
) -> Response:
    await service.purge(user.id, item_type, item_id)
    return Response(status_code=status.HTTP_202_ACCEPTED)
