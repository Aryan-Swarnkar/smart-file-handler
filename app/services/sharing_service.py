"""Direct permission grants (viewer | editor) + public share links.

Grants: owner-only, share by email (unknown email -> 404; enumeration
trade-off documented in docs/SECURITY.md; rate limited). Links: token =
secrets.token_urlsafe(32), only its sha256 is stored, plaintext shown once;
viewer-only with optional password/expiry/download flag. Anonymous routes are
view-only; revoked/expired/wrong-password/unknown all return an identical
404; link validity is NEVER cached - revocation applies on the next request.
Every create/revoke/grant writes an audit_log row in the same transaction.
Phase 8.
May depend on: access_service, repositories.permissions,
repositories.share_links, audit_service.

Decisions locked with the user (Plan review, Phase 8):
- Grants are target-scoped sub-resources keyed by grantee id; create on an
  existing grant is 409, PATCH/DELETE on a missing grant is 404.
- Self-grants are 422 (a meaningless row that would confuse the listing).
- Link management is OWNER-only, like grants (an editor cannot mint a public
  door into someone else's tree).
- GET /shared-with-me lists DIRECT grants only; inherited descendants appear
  under their shared root when browsed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import NamedTuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
)
from app.core.logging import get_logger
from app.db.models import (
    File,
    FileStatus,
    Folder,
    Permission,
    PermissionRole,
    ShareLink,
)
from app.repositories.files import FileRepository, decode_cursor
from app.repositories.folders import FolderRepository
from app.repositories.permissions import (
    GrantCursor,
    GrantPage,
    GrantRow,
    PermissionRepository,
    SharedCursor,
    SharedPage,
    SharedSort,
    decode_grant_cursor,
    decode_shared_cursor,
)
from app.repositories.share_links import LinkPage, ShareLinkRepository
from app.repositories.users import UserRepository
from app.services.access_service import AccessRole, AccessService
from app.services.audit_service import AuditService
from app.services.security import hash_password_async, new_share_token

logger = get_logger(__name__)


class CreatedLink(NamedTuple):
    link: ShareLink
    # Plaintext token: returned to the creator exactly once, never stored.
    token: str


class SharingService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._users = UserRepository(session)
        self._grants = PermissionRepository(session)
        self._files = FileRepository(session)
        self._folders = FolderRepository(session)
        self._links = ShareLinkRepository(session)
        self._access = AccessService(session)
        self._audit = AuditService(session)

    # --- internal gates -----------------------------------------------------

    async def _require_target_owner(
        self,
        actor_id: uuid.UUID,
        *,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
    ) -> Folder | File:
        """Sharing is OWNER-only. Missing target and non-owner collapse into
        the same 404 (never 403 — the caller must not learn the target
        exists)."""
        if folder_id is not None:
            folder = await self._folders.get_fresh(folder_id)
            if folder is None:
                raise NotFoundError("Resource not found.")
            await self._access.require_role(actor_id, folder, AccessRole.OWNER)
            return folder
        file = await self._files.get_fresh(file_id)  # type: ignore[arg-type]
        if file is None:
            raise NotFoundError("Resource not found.")
        await self._access.require_role(actor_id, file, AccessRole.OWNER)
        return file

    @staticmethod
    def _target_details(target: Folder | File) -> dict[str, str]:
        return {
            "target_type": "folder" if isinstance(target, Folder) else "file",
            "target_id": str(target.id),
        }

    async def _create_or_conflict(
        self,
        *,
        grantee_id: uuid.UUID,
        role: PermissionRole,
        folder_id: uuid.UUID | None,
        file_id: uuid.UUID | None,
        granted_by_id: uuid.UUID,
    ) -> Permission:
        """Insert one grant, mapping the (grantee, target) unique race to 409.

        Two concurrent identical POSTs can both pass the existence probe; the
        unique constraint is the referee, and the loser must see the same 409
        a sequential duplicate sees — not a 500.
        """
        try:
            return await self._grants.create_grant(
                grantee_id=grantee_id,
                role=role,
                folder_id=folder_id,
                file_id=file_id,
                granted_by_id=granted_by_id,
            )
        except IntegrityError as exc:
            raise ConflictError(
                "This user already has access to the item.", code="grant_exists"
            ) from exc

    # --- grants -------------------------------------------------------------

    async def grant(
        self,
        actor_id: uuid.UUID,
        *,
        email: str,
        role: PermissionRole,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
    ) -> GrantRow:
        target = await self._require_target_owner(
            actor_id, folder_id=folder_id, file_id=file_id
        )
        # citext makes the DB lookup case-insensitive; lower() keeps audit
        # rows and rate-limit keys stable regardless of client casing.
        grantee = await self._users.get_by_email(email.strip().lower())
        if grantee is None:
            # Documented enumeration trade-off: docs/SECURITY.md.
            raise NotFoundError("Resource not found.")
        if grantee.id == actor_id:
            raise DomainValidationError(
                "You cannot share an item with yourself.", code="self_share"
            )
        existing = await self._grants.get_grant(
            grantee_id=grantee.id, folder_id=folder_id, file_id=file_id
        )
        if existing is not None:
            raise ConflictError(
                "This user already has access to the item.", code="grant_exists"
            )
        grant = await self._create_or_conflict(
            grantee_id=grantee.id,
            role=role,
            folder_id=folder_id,
            file_id=file_id,
            granted_by_id=actor_id,
        )
        await self._audit.record(
            actor_id,
            "share.granted",
            {
                **self._target_details(target),
                "grantee_id": str(grantee.id),
                "grantee_email": grantee.email,
                "role": role.value,
            },
        )
        await self._session.commit()
        logger.info(
            "share_granted",
            actor_id=str(actor_id),
            grantee_id=str(grantee.id),
            **self._target_details(target),
        )
        return GrantRow(
            permission_id=grant.id,
            grantee_id=grantee.id,
            email=grantee.email,
            role=grant.role,
            created_at=grant.created_at,
        )

    async def update_grant(
        self,
        actor_id: uuid.UUID,
        *,
        grantee_id: uuid.UUID,
        role: PermissionRole,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
    ) -> GrantRow:
        target = await self._require_target_owner(
            actor_id, folder_id=folder_id, file_id=file_id
        )
        grant = await self._grants.get_grant(
            grantee_id=grantee_id, folder_id=folder_id, file_id=file_id
        )
        if grant is None:
            raise NotFoundError("Grant not found.")
        grantee = await self._users.get_by_id(grantee_id)
        if grantee is None:  # CASCADE removed the grant too; defensive
            raise NotFoundError("Grant not found.")
        if grant.role is role:
            # Idempotent PATCH: no state change, nothing to audit.
            return GrantRow(
                permission_id=grant.id,
                grantee_id=grantee.id,
                email=grantee.email,
                role=grant.role,
                created_at=grant.created_at,
            )
        grant.role = role
        await self._audit.record(
            actor_id,
            "share.role_changed",
            {
                **self._target_details(target),
                "grantee_id": str(grantee.id),
                "grantee_email": grantee.email,
                "role": role.value,
            },
        )
        await self._session.commit()
        logger.info(
            "share_role_changed",
            actor_id=str(actor_id),
            grantee_id=str(grantee.id),
            role=role.value,
            **self._target_details(target),
        )
        return GrantRow(
            permission_id=grant.id,
            grantee_id=grantee.id,
            email=grantee.email,
            role=grant.role,
            created_at=grant.created_at,
        )

    async def revoke_grant(
        self,
        actor_id: uuid.UUID,
        *,
        grantee_id: uuid.UUID,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
    ) -> None:
        """Delete the grant. Revocation applies on the grantee's NEXT request
        (no authz cache exists anywhere — AGENTS rule 7)."""
        target = await self._require_target_owner(
            actor_id, folder_id=folder_id, file_id=file_id
        )
        grant = await self._grants.get_grant(
            grantee_id=grantee_id, folder_id=folder_id, file_id=file_id
        )
        if grant is None:
            raise NotFoundError("Grant not found.")
        await self._grants.delete_grant(grant)
        await self._audit.record(
            actor_id,
            "share.revoked",
            {**self._target_details(target), "grantee_id": str(grantee_id)},
        )
        await self._session.commit()
        logger.info(
            "share_revoked",
            actor_id=str(actor_id),
            grantee_id=str(grantee_id),
            **self._target_details(target),
        )

    async def list_grants(
        self,
        actor_id: uuid.UUID,
        *,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
        limit: int,
        cursor: str | None,
    ) -> GrantPage:
        await self._require_target_owner(
            actor_id, folder_id=folder_id, file_id=file_id
        )
        decoded: GrantCursor | None = None
        if cursor:
            try:
                decoded = decode_grant_cursor(cursor)
            except (ValueError, UnicodeDecodeError) as exc:
                raise DomainValidationError(
                    "Malformed pagination cursor.", code="bad_cursor"
                ) from exc
        return await self._grants.list_grants_page(
            folder_id=folder_id, file_id=file_id, limit=limit, cursor=decoded
        )

    async def shared_with_me(
        self,
        actor_id: uuid.UUID,
        *,
        sort: SharedSort,
        limit: int,
        cursor: str | None,
    ) -> SharedPage:
        decoded: SharedCursor | None = None
        if cursor:
            try:
                decoded = decode_shared_cursor(cursor, sort)
            except (ValueError, UnicodeDecodeError) as exc:
                raise DomainValidationError(
                    "Malformed pagination cursor.", code="bad_cursor"
                ) from exc
        return await self._grants.shared_with_me_page(
            actor_id=actor_id, sort=sort, limit=limit, cursor=decoded
        )

    # --- public links -------------------------------------------------------

    async def create_link(
        self,
        actor_id: uuid.UUID,
        *,
        allow_download: bool,
        password: str | None,
        expires_at: datetime | None,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
    ) -> CreatedLink:
        target = await self._require_target_owner(
            actor_id, folder_id=folder_id, file_id=file_id
        )
        # Q2 decision (Phase 8.5): a quarantined file can never become
        # servable again (the scan pipeline deleted its bytes; quarantine is
        # terminal), so minting a link would create a permanently dead URL.
        # A TRASHED target is still allowed: restore revives its links
        # (tested semantics), so it is a reversible mistake, not a dead end.
        if isinstance(target, File) and target.status is FileStatus.QUARANTINED:
            raise DomainValidationError(
                "A quarantined file cannot be shared publicly.",
                code="target_not_shareable",
            )
        if expires_at is not None:
            # Accept naive timestamps as UTC so a client without timezone
            # info cannot silently create an already-expired (or immortal)
            # link.
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at <= datetime.now(UTC):
                raise DomainValidationError(
                    "Expiry must be in the future.", code="expires_in_past"
                )
        token, token_hash = new_share_token()
        link = await self._links.create(
            created_by_id=actor_id,
            token_hash=token_hash,
            folder_id=folder_id,
            file_id=file_id,
            password_hash=await hash_password_async(password) if password else None,
            expires_at=expires_at,
            allow_download=allow_download,
        )
        await self._audit.record(
            actor_id,
            "share.link_created",
            {
                **self._target_details(target),
                "link_id": str(link.id),
                "allow_download": allow_download,
                "has_password": password is not None,
                "expires_at": expires_at.isoformat() if expires_at else None,
            },
        )
        await self._session.commit()
        logger.info(
            "share_link_created",
            actor_id=str(actor_id),
            link_id=str(link.id),
            **self._target_details(target),
        )
        return CreatedLink(link=link, token=token)

    async def list_links(
        self,
        actor_id: uuid.UUID,
        *,
        folder_id: uuid.UUID | None = None,
        file_id: uuid.UUID | None = None,
        limit: int,
        cursor: str | None,
    ) -> LinkPage:
        await self._require_target_owner(
            actor_id, folder_id=folder_id, file_id=file_id
        )
        decoded: tuple[datetime, uuid.UUID] | None = None
        if cursor:
            try:
                decoded = decode_cursor(cursor)
            except (ValueError, UnicodeDecodeError) as exc:
                raise DomainValidationError(
                    "Malformed pagination cursor.", code="bad_cursor"
                ) from exc
        return await self._links.list_page(
            folder_id=folder_id, file_id=file_id, limit=limit, cursor=decoded
        )

    async def revoke_link(self, actor_id: uuid.UUID, link_id: uuid.UUID) -> None:
        """Idempotent revoke: a second call is a 204 no-op (no second audit
        row). Ownership is resolved on the LINK'S TARGET, so a non-owner gets
        the same 404 as an unknown id."""
        link = await self._links.get_by_id(link_id)
        if link is None:
            raise NotFoundError("Link not found.")
        target = await self._require_target_owner(
            actor_id, folder_id=link.folder_id, file_id=link.file_id
        )
        changed = await self._links.revoke(link_id)
        if changed:
            await self._audit.record(
                actor_id,
                "share.link_revoked",
                {**self._target_details(target), "link_id": str(link_id)},
            )
        await self._session.commit()
        if changed:
            logger.info(
                "share_link_revoked",
                actor_id=str(actor_id),
                link_id=str(link_id),
                **self._target_details(target),
            )
