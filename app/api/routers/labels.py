"""Labels browse API: GET /labels, GET /labels/{id}/files (Phase 10).

HTTP shapes only; access-checked and keyset paginated via services.
"""

from __future__ import annotations

import uuid
from typing import Annotated, cast

from fastapi import APIRouter, Query

from app.api.deps import CurrentUser, LabelsApi
from app.schemas.files import FileOut
from app.schemas.labels import (
    LabelFilesPageOut,
    LabelKindLiteral,
    LabelOut,
    LabelPageOut,
)

router = APIRouter(prefix="/labels", tags=["labels"])


@router.get(
    "",
    response_model=LabelPageOut,
    summary="The caller's labels with live file counts (name ASC)",
)
async def list_labels(
    user: CurrentUser,
    service: LabelsApi,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
) -> LabelPageOut:
    page = await service.list_labels(user.id, limit=limit, cursor=cursor)
    return LabelPageOut(
        items=[
            LabelOut(
                id=row.id,
                name=row.name,
                kind=cast(LabelKindLiteral, row.kind),
                file_count=row.file_count,
            )
            for row in page.items
        ],
        next_cursor=page.next_cursor,
    )


@router.get(
    "/{label_id}/files",
    response_model=LabelFilesPageOut,
    summary="Live files carrying one label (newest first, keyset pagination)",
)
async def list_label_files(
    label_id: uuid.UUID,
    user: CurrentUser,
    service: LabelsApi,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
) -> LabelFilesPageOut:
    page = await service.list_label_files(
        user.id, label_id, limit=limit, cursor=cursor
    )
    return LabelFilesPageOut(
        items=[FileOut.model_validate(f, from_attributes=True) for f in page.items],
        next_cursor=page.next_cursor,
    )
