"""Search API: GET /search (Phase 9).

HTTP shapes only. `q` and every filter are optional individually, but at least
one of them must be present (422 empty_query otherwise) so the endpoint is
never a silent "list everything". `label` is the label's UUID; both `label`
and `folder_id` are access-checked in the service (404 when unreachable).
"""

from __future__ import annotations

import uuid
from typing import Annotated, cast

from fastapi import APIRouter, Query

from app.api.deps import CurrentUser, SearchApi
from app.core.errors import DomainValidationError
from app.db.models import FileKind
from app.schemas.files import FileKindLiteral
from app.schemas.search import SearchItemOut, SearchPageOut

router = APIRouter(prefix="/search", tags=["search"])


@router.get(
    "",
    response_model=SearchPageOut,
    summary="Search files: full-text + fuzzy name, ranked, keyset paginated",
)
async def search(
    user: CurrentUser,
    service: SearchApi,
    q: Annotated[str | None, Query(max_length=200)] = None,
    kind: Annotated[str | None, Query()] = None,
    label: Annotated[uuid.UUID | None, Query()] = None,
    folder_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
) -> SearchPageOut:
    try:
        kind_value = FileKind(kind) if kind else None
    except ValueError as exc:
        # Same envelope as GET /files' filter errors, never a 500.
        raise DomainValidationError(
            "Invalid filter value; kind must be one of image|pdf|other.",
            code="bad_filter",
        ) from exc

    page = await service.search(
        user.id,
        q=q,
        kind=kind_value.value if kind_value else None,
        label_id=label,
        folder_id=folder_id,
        limit=limit,
        cursor=cursor,
    )
    return SearchPageOut(
        items=[
            SearchItemOut(
                id=row.id,
                name=row.name,
                kind=cast(FileKindLiteral | None, row.kind),
                mime_type=row.mime_type,
                size_bytes=row.size_bytes,
                folder_id=row.folder_id,
                created_at=row.created_at,
                rank=row.rank,
            )
            for row in page.items
        ],
        next_cursor=page.next_cursor,
    )
