"""Anonymous public-link routes: GET /s/{token} and descendants (Phase 8).

View-only. Revoked/expired/wrong-password/unknown -> identical 404. No
caching of link validity; Referrer-Policy: no-referrer; strict IP+token
rate limit; downloads are 5-minute presigned GETs.

The password travels per request as ?pw= (no cookie/session), so a revoked
link cannot be kept alive by client state. The token appears only in the URL
path; no response body or error message echoes it.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from app.api.deps import (
    PublicLinksApi,
    RedisClient,
    enforce_bucket_rate_limit,
)
from app.core.config import get_settings
from app.db.models import Folder, ShareLink
from app.schemas.sharing import (
    PublicEntryOut,
    PublicFileOut,
    PublicFolderContentsOut,
    PublicFolderOut,
    PublicLinkInfo,
    PublicRootOut,
)

router = APIRouter(prefix="/s", tags=["public"])


def _harden(response: Response) -> None:
    """The token lives in the URL path: it must not leak via Referer, and a
    revocation must never be outrun by a cache."""
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"


async def _limit(request: Request, redis: RedisClient, token: str) -> None:
    await enforce_bucket_rate_limit(
        request,
        redis,
        bucket="public_link",
        key=token,
        per_minute=get_settings().PUBLIC_LINK_RATELIMIT_PER_MINUTE,
        action="public link",
    )


def _link_info(link: ShareLink) -> PublicLinkInfo:
    return PublicLinkInfo(
        allow_download=link.allow_download,
        has_password=link.password_hash is not None,
        expires_at=link.expires_at,
    )


def _folder_out(folder: Folder) -> PublicFolderOut:
    return PublicFolderOut.model_validate(folder, from_attributes=True)


@router.get(
    "/{token}",
    response_model=PublicRootOut,
    summary="Public link root (linked folder or file metadata)",
)
async def get_link_root(
    token: str,
    response: Response,
    service: PublicLinksApi,
    request: Request,
    redis: RedisClient,
    pw: Annotated[str | None, Query(max_length=128)] = None,
) -> PublicRootOut:
    await _limit(request, redis, token)
    root = await service.get_root(token, pw)
    _harden(response)
    if root.folder is not None:
        return PublicRootOut(
            kind="folder",
            link=_link_info(root.link),
            folder=_folder_out(root.folder),
        )
    assert root.file is not None  # XOR CHECK: a link has exactly one target
    return PublicRootOut(
        kind="file",
        link=_link_info(root.link),
        file=PublicFileOut(
            id=root.file.id,
            name=root.file.original_name,
            mime_type=root.file.mime_type,
            size_bytes=root.file.size_bytes,
            kind=root.file.kind.value if root.file.kind else None,
            created_at=root.file.created_at,
            url=root.url,
            url_expires_in=root.url_expires_in,
        ),
    )


@router.get(
    "/{token}/folders/{folder_id}",
    response_model=PublicFolderContentsOut,
    summary="One folder inside the link's scope + its children",
)
async def get_link_folder(
    token: str,
    folder_id: uuid.UUID,
    response: Response,
    service: PublicLinksApi,
    request: Request,
    redis: RedisClient,
    pw: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query()] = None,
) -> PublicFolderContentsOut:
    await _limit(request, redis, token)
    view = await service.get_folder(
        token, pw, folder_id=folder_id, limit=limit, cursor=cursor
    )
    _harden(response)
    return PublicFolderContentsOut(
        folder=_folder_out(view.folder),
        items=[
            PublicEntryOut(
                type=entry.item_type,  # type: ignore[arg-type]
                id=entry.item_id,
                name=entry.name,
                created_at=entry.created_at,
                mime_type=entry.mime_type,
                size_bytes=entry.size_bytes,
                kind=entry.kind,  # type: ignore[arg-type]
            )
            for entry in view.entries.items
        ],
        next_cursor=view.entries.next_cursor,
    )


@router.get(
    "/{token}/files/{file_id}",
    response_model=PublicFileOut,
    summary="One file inside the link's scope (presigned GET unless view-only)",
)
async def get_link_file(
    token: str,
    file_id: uuid.UUID,
    response: Response,
    service: PublicLinksApi,
    request: Request,
    redis: RedisClient,
    pw: Annotated[str | None, Query(max_length=128)] = None,
    download: Annotated[bool, Query()] = False,
) -> PublicFileOut:
    await _limit(request, redis, token)
    view = await service.get_file(
        token, pw, file_id=file_id, download=download
    )
    _harden(response)
    file = view.file
    return PublicFileOut(
        id=file.id,
        name=file.original_name,
        mime_type=file.mime_type,
        size_bytes=file.size_bytes,
        kind=file.kind.value if file.kind else None,
        created_at=file.created_at,
        url=view.url,
        url_expires_in=view.url_expires_in,
    )
