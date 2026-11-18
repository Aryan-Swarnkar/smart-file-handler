"""Sharing API: permission grants + public-link management (Phase 8).

HTTP shapes only. Share-by-email and link creation are rate limited; owner
checks live in services.sharing_service.

Grant shape: target-scoped sub-resources keyed by grantee id.
    POST   /folders/{id}/grants              -> 201, 409 if already granted
    GET    /folders/{id}/grants              -> keyset page (by grantee email)
    PATCH  /folders/{id}/grants/{grantee_id} -> 200, 404 if missing
    DELETE /folders/{id}/grants/{grantee_id} -> 204, 404 if missing
    (same for /files/{id}/grants)
    GET    /shared-with-me                   -> direct grants only
Links (management is owner-only):
    POST   /folders/{id}/links | /files/{id}/links -> 201 (token shown once)
    GET    /folders/{id}/links | /files/{id}/links -> keyset page
    DELETE /links/{link_id}                         -> 204 (idempotent)
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response, status

from app.api.deps import (
    CurrentUser,
    RedisClient,
    SharingApi,
    enforce_bucket_rate_limit,
)
from app.core.config import get_settings
from app.core.errors import DomainValidationError
from app.db.models import PermissionRole, ShareLink
from app.repositories.permissions import GrantRow
from app.schemas.sharing import (
    GrantIn,
    GrantOut,
    GrantPageOut,
    GrantRoleIn,
    LinkCreatedOut,
    LinkCreateIn,
    LinkOut,
    LinkPageOut,
    SharedItemOut,
    SharedPageOut,
)

router = APIRouter(tags=["sharing"])


def _grant_out(row: GrantRow) -> GrantOut:
    return GrantOut(
        permission_id=row.permission_id,
        grantee_id=row.grantee_id,
        email=row.email,
        role=row.role.value,
        created_at=row.created_at,
    )


def _link_out(link: ShareLink) -> LinkOut:
    return LinkOut(
        id=link.id,
        allow_download=link.allow_download,
        has_password=link.password_hash is not None,
        expires_at=link.expires_at,
        revoked_at=link.revoked_at,
        created_at=link.created_at,
    )


async def _share_rate_limit(request: Request, redis: RedisClient, email: str) -> None:
    """Share-by-email is the enumeration surface (docs/SECURITY.md) — throttle
    it per email+IP with the same token bucket auth uses."""
    await enforce_bucket_rate_limit(
        request,
        redis,
        bucket="share_email",
        key=email.strip().lower(),
        per_minute=get_settings().SHARE_EMAIL_RATELIMIT_PER_MINUTE,
        action="share",
    )


# --- folder grants ------------------------------------------------------------


@router.post(
    "/folders/{folder_id}/grants",
    response_model=GrantOut,
    status_code=status.HTTP_201_CREATED,
    summary="Share a folder with a user (owner only, viewer|editor)",
)
async def grant_on_folder(
    folder_id: uuid.UUID,
    payload: GrantIn,
    user: CurrentUser,
    service: SharingApi,
    request: Request,
    redis: RedisClient,
) -> GrantOut:
    await _share_rate_limit(request, redis, str(payload.email))
    row = await service.grant(
        user.id,
        email=str(payload.email),
        role=PermissionRole(payload.role),
        folder_id=folder_id,
    )
    return _grant_out(row)


@router.get(
    "/folders/{folder_id}/grants",
    response_model=GrantPageOut,
    summary="Who is this folder shared with (owner only)",
)
async def list_folder_grants(
    folder_id: uuid.UUID,
    user: CurrentUser,
    service: SharingApi,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query()] = None,
) -> GrantPageOut:
    page = await service.list_grants(
        user.id, folder_id=folder_id, limit=limit, cursor=cursor
    )
    return GrantPageOut(
        items=[_grant_out(row) for row in page.items],
        next_cursor=page.next_cursor,
    )


@router.patch(
    "/folders/{folder_id}/grants/{grantee_id}",
    response_model=GrantOut,
    summary="Change a grantee's role (owner only)",
)
async def update_folder_grant(
    folder_id: uuid.UUID,
    grantee_id: uuid.UUID,
    payload: GrantRoleIn,
    user: CurrentUser,
    service: SharingApi,
) -> GrantOut:
    row = await service.update_grant(
        user.id,
        grantee_id=grantee_id,
        role=PermissionRole(payload.role),
        folder_id=folder_id,
    )
    return _grant_out(row)


@router.delete(
    "/folders/{folder_id}/grants/{grantee_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a grant (owner only; applies on the next request)",
)
async def revoke_folder_grant(
    folder_id: uuid.UUID,
    grantee_id: uuid.UUID,
    user: CurrentUser,
    service: SharingApi,
) -> Response:
    await service.revoke_grant(user.id, grantee_id=grantee_id, folder_id=folder_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- file grants ---------------------------------------------------------------


@router.post(
    "/files/{file_id}/grants",
    response_model=GrantOut,
    status_code=status.HTTP_201_CREATED,
    summary="Share a file with a user (owner only, viewer|editor)",
)
async def grant_on_file(
    file_id: uuid.UUID,
    payload: GrantIn,
    user: CurrentUser,
    service: SharingApi,
    request: Request,
    redis: RedisClient,
) -> GrantOut:
    await _share_rate_limit(request, redis, str(payload.email))
    row = await service.grant(
        user.id,
        email=str(payload.email),
        role=PermissionRole(payload.role),
        file_id=file_id,
    )
    return _grant_out(row)


@router.get(
    "/files/{file_id}/grants",
    response_model=GrantPageOut,
    summary="Who is this file shared with (owner only)",
)
async def list_file_grants(
    file_id: uuid.UUID,
    user: CurrentUser,
    service: SharingApi,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query()] = None,
) -> GrantPageOut:
    page = await service.list_grants(
        user.id, file_id=file_id, limit=limit, cursor=cursor
    )
    return GrantPageOut(
        items=[_grant_out(row) for row in page.items],
        next_cursor=page.next_cursor,
    )


@router.patch(
    "/files/{file_id}/grants/{grantee_id}",
    response_model=GrantOut,
    summary="Change a grantee's role (owner only)",
)
async def update_file_grant(
    file_id: uuid.UUID,
    grantee_id: uuid.UUID,
    payload: GrantRoleIn,
    user: CurrentUser,
    service: SharingApi,
) -> GrantOut:
    row = await service.update_grant(
        user.id,
        grantee_id=grantee_id,
        role=PermissionRole(payload.role),
        file_id=file_id,
    )
    return _grant_out(row)


@router.delete(
    "/files/{file_id}/grants/{grantee_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a grant (owner only; applies on the next request)",
)
async def revoke_file_grant(
    file_id: uuid.UUID,
    grantee_id: uuid.UUID,
    user: CurrentUser,
    service: SharingApi,
) -> Response:
    await service.revoke_grant(user.id, grantee_id=grantee_id, file_id=file_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- shared-with-me -------------------------------------------------------------


@router.get(
    "/shared-with-me",
    response_model=SharedPageOut,
    summary="Items shared directly with the caller (keyset paginated)",
)
async def shared_with_me(
    user: CurrentUser,
    service: SharingApi,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
    sort: Annotated[str, Query()] = "name",
) -> SharedPageOut:
    if sort not in ("name", "created_at"):
        raise DomainValidationError(
            "Invalid sort value; must be one of name|created_at.",
            code="bad_filter",
        )
    page = await service.shared_with_me(
        user.id,
        sort=sort,  # type: ignore[arg-type]  # validated just above
        limit=limit,
        cursor=cursor,
    )
    return SharedPageOut(
        items=[
            SharedItemOut(
                type=item.item_type,  # type: ignore[arg-type]
                id=item.item_id,
                name=item.name,
                role=item.role.value,
                owner_id=item.owner_id,
                owner_email=item.owner_email,
                created_at=item.created_at,
                shared_at=item.shared_at,
            )
            for item in page.items
        ],
        next_cursor=page.next_cursor,
    )


# --- public links (management) ---------------------------------------------------


@router.post(
    "/folders/{folder_id}/links",
    response_model=LinkCreatedOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a public link for a folder (token shown once)",
)
async def create_folder_link(
    folder_id: uuid.UUID,
    payload: LinkCreateIn,
    user: CurrentUser,
    service: SharingApi,
) -> LinkCreatedOut:
    created = await service.create_link(
        user.id,
        allow_download=payload.allow_download,
        password=(
            payload.password.get_secret_value() if payload.password else None
        ),
        expires_at=payload.expires_at,
        folder_id=folder_id,
    )
    return LinkCreatedOut(
        **_link_out(created.link).model_dump(), token=created.token, url=f"/s/{created.token}"
    )


@router.post(
    "/files/{file_id}/links",
    response_model=LinkCreatedOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a public link for a file (token shown once)",
)
async def create_file_link(
    file_id: uuid.UUID,
    payload: LinkCreateIn,
    user: CurrentUser,
    service: SharingApi,
) -> LinkCreatedOut:
    created = await service.create_link(
        user.id,
        allow_download=payload.allow_download,
        password=(
            payload.password.get_secret_value() if payload.password else None
        ),
        expires_at=payload.expires_at,
        file_id=file_id,
    )
    return LinkCreatedOut(
        **_link_out(created.link).model_dump(), token=created.token, url=f"/s/{created.token}"
    )


@router.get(
    "/folders/{folder_id}/links",
    response_model=LinkPageOut,
    summary="Links on this folder, newest first (owner only)",
)
async def list_folder_links(
    folder_id: uuid.UUID,
    user: CurrentUser,
    service: SharingApi,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
) -> LinkPageOut:
    page = await service.list_links(
        user.id, folder_id=folder_id, limit=limit, cursor=cursor
    )
    return LinkPageOut(
        items=[_link_out(link) for link in page.items],
        next_cursor=page.next_cursor,
    )


@router.get(
    "/files/{file_id}/links",
    response_model=LinkPageOut,
    summary="Links on this file, newest first (owner only)",
)
async def list_file_links(
    file_id: uuid.UUID,
    user: CurrentUser,
    service: SharingApi,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
) -> LinkPageOut:
    page = await service.list_links(
        user.id, file_id=file_id, limit=limit, cursor=cursor
    )
    return LinkPageOut(
        items=[_link_out(link) for link in page.items],
        next_cursor=page.next_cursor,
    )


@router.delete(
    "/links/{link_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a public link (owner only, idempotent)",
)
async def revoke_link(
    link_id: uuid.UUID, user: CurrentUser, service: SharingApi
) -> Response:
    await service.revoke_link(user.id, link_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
