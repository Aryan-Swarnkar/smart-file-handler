"""Anonymous public-link surface (Phase 8).

Actor-less by design: every method starts from the token, never from a user.
The 404 FAMILY is the core invariant — unknown token, revoked link, expired
link, wrong/missing password, trashed target and out-of-scope target all
raise the SAME NotFoundError("Resource not found."). Anything that
distinguishes them would turn a guessed URL into an oracle.

Link validity is re-read on EVERY request (row + target + ancestor chain), so
revocation and trash apply on the next request; nothing is cached (AGENTS
rule 7). Password checks use the argon2 hasher from services.security.

Scope rules:
- folder link: the linked folder and its DESCENDANTS only (depth-capped CTE),
  never siblings or parents.
- file link: exactly that file.
- allow_download=False: images stay viewable inline (rendering is not a
  download); non-images return metadata only with no URL, and an explicit
  download request is 403.
- anonymous visibility (Phase 8.5): a file is exposed only when its status is
  NOT quarantined / pending_upload / failed. The owner's own views keep the
  looser rule (upload state is theirs to poll); a public viewer must never be
  handed a presigned URL for bytes that are absent, unsafe or permanently
  broken.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import DomainValidationError, ForbiddenError, NotFoundError
from app.db.models import File, FileKind, FileStatus, Folder, ShareLink
from app.repositories.files import FileRepository
from app.repositories.folders import FolderRepository
from app.repositories.share_links import (
    EntryPage,
    ShareLinkRepository,
    decode_entry_cursor,
)
from app.services.security import verify_password_async
from app.services.sniffing import sanitize_filename
from app.services.storage_service import StorageService


class PublicRoot(NamedTuple):
    link: ShareLink
    folder: Folder | None
    file: File | None
    url: str | None
    url_expires_in: int | None


class PublicFileView(NamedTuple):
    link: ShareLink
    file: File
    url: str | None
    url_expires_in: int | None


class PublicFolderView(NamedTuple):
    link: ShareLink
    folder: Folder
    entries: EntryPage


class PublicLinkService:
    def __init__(self, session: AsyncSession, storage: StorageService) -> None:
        self._links = ShareLinkRepository(session)
        self._folders = FolderRepository(session)
        self._files = FileRepository(session)
        self._storage = storage

    # --- resolution gates ---------------------------------------------------

    async def _resolve(self, token: str, password: str | None) -> ShareLink:
        """Token -> ShareLink, or the one 404. Checks run in cheapest-first
        order but every failure raises the identical error."""
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        link = await self._links.get_by_token_hash(digest)
        if link is None:
            raise NotFoundError("Resource not found.")
        if link.revoked_at is not None:
            raise NotFoundError("Resource not found.")
        if link.expires_at is not None and link.expires_at <= datetime.now(UTC):
            raise NotFoundError("Resource not found.")
        if link.password_hash is not None and (
            not password
            or not await verify_password_async(link.password_hash, password)
        ):
            raise NotFoundError("Resource not found.")
        return link

    async def _live_folder(self, folder_id: uuid.UUID) -> Folder:
        folder = await self._folders.get_fresh(folder_id)
        if folder is None or await self._folders.trashed_in_chain(folder_id):
            raise NotFoundError("Resource not found.")
        return folder

    async def _live_file(self, file_id: uuid.UUID) -> File:
        """A link never outlives the target's safety/availability state.

        Deleted, trashed-chain, quarantined, still-uploading and failed files
        are all the same 404: a public viewer must never receive a presigned
        URL that points at bytes which do not exist or must not be served
        (Phase 8.5 visibility rule; the owner's own views are unchanged).
        """
        file = await self._files.get_fresh(file_id)
        if file is None or file.deleted_at is not None:
            raise NotFoundError("Resource not found.")
        if file.status in (
            FileStatus.QUARANTINED,
            FileStatus.PENDING_UPLOAD,
            FileStatus.FAILED,
        ):
            raise NotFoundError("Resource not found.")
        if file.folder_id is not None and await self._folders.trashed_in_chain(
            file.folder_id
        ):
            raise NotFoundError("Resource not found.")
        return file

    async def _signed_url(
        self, link: ShareLink, file: File, *, download: bool
    ) -> tuple[str | None, int | None]:
        """5-minute presigned GET, or (None, None) for a metadata-only view.

        Images render inline unless an explicit download is requested;
        non-images are always attachments (inline HTML/SVG is exactly what
        the sniff gate refuses to store)."""
        is_image = file.kind is FileKind.IMAGE
        if download:
            if not link.allow_download:
                raise ForbiddenError(
                    "Downloads are disabled for this link.",
                    code="download_forbidden",
                )
            force_download = True
        elif is_image:
            force_download = False
        elif link.allow_download:
            force_download = True
        else:
            return None, None
        url, expires = await self._storage.presign_get(
            file.storage_key,
            force_download,
            filename=sanitize_filename(file.original_name),
            expires=get_settings().FILE_URL_EXPIRE_SECONDS,
        )
        return url, expires

    # --- anonymous reads ----------------------------------------------------

    async def get_root(self, token: str, password: str | None) -> PublicRoot:
        link = await self._resolve(token, password)
        if link.folder_id is not None:
            folder = await self._live_folder(link.folder_id)
            return PublicRoot(
                link=link, folder=folder, file=None, url=None, url_expires_in=None
            )
        if link.file_id is None:  # pragma: no cover — XOR CHECK forbids it
            raise NotFoundError("Resource not found.")
        file = await self._live_file(link.file_id)
        url, expires = await self._signed_url(link, file, download=False)
        return PublicRoot(
            link=link, folder=None, file=file, url=url, url_expires_in=expires
        )

    async def get_file(
        self,
        token: str,
        password: str | None,
        *,
        file_id: uuid.UUID | None,
        download: bool,
    ) -> PublicFileView:
        link = await self._resolve(token, password)
        if link.file_id is not None:
            if file_id is not None and file_id != link.file_id:
                raise NotFoundError("Resource not found.")
            file = await self._live_file(link.file_id)
        else:
            # Folder link: only descendants. The root folder itself cannot
            # contain a file, so ids outside the subtree are the same 404 as
            # a sibling/parent probe.
            if file_id is None or link.folder_id is None:
                raise NotFoundError("Resource not found.")
            file = await self._live_file(file_id)
            if file.folder_id is None or not await self._folders.subtree_contains(
                link.folder_id, file.folder_id
            ):
                raise NotFoundError("Resource not found.")
        url, expires = await self._signed_url(link, file, download=download)
        return PublicFileView(link=link, file=file, url=url, url_expires_in=expires)

    async def get_folder(
        self,
        token: str,
        password: str | None,
        *,
        folder_id: uuid.UUID,
        limit: int,
        cursor: str | None,
    ) -> PublicFolderView:
        link = await self._resolve(token, password)
        if link.folder_id is None:
            raise NotFoundError("Resource not found.")
        if not await self._folders.subtree_contains(link.folder_id, folder_id):
            raise NotFoundError("Resource not found.")
        folder = await self._live_folder(folder_id)
        decoded = None
        if cursor:
            try:
                decoded = decode_entry_cursor(cursor)
            except (ValueError, UnicodeDecodeError) as exc:
                raise DomainValidationError(
                    "Malformed pagination cursor.", code="bad_cursor"
                ) from exc
        entries = await self._links.list_tree_children(
            folder_id=folder_id, limit=limit, cursor=decoded
        )
        return PublicFolderView(link=link, folder=folder, entries=entries)
