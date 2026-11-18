"""Request/response models for sharing + public links (Phase 8)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr

RoleLiteral = Literal["viewer", "editor"]
SharedItemLiteral = Literal["file", "folder"]
PublicFileKindLiteral = Literal["image", "pdf", "other"]


# --- authenticated: grants ---------------------------------------------------


class GrantIn(BaseModel):
    email: EmailStr
    role: RoleLiteral


class GrantRoleIn(BaseModel):
    role: RoleLiteral


class GrantOut(BaseModel):
    """One (grantee, target) grant. `email` is resolved server-side."""

    permission_id: UUID
    grantee_id: UUID
    email: str
    role: RoleLiteral
    created_at: datetime


class GrantPageOut(BaseModel):
    items: list[GrantOut]
    next_cursor: str | None


class SharedItemOut(BaseModel):
    type: SharedItemLiteral
    id: UUID
    name: str
    role: RoleLiteral
    owner_id: UUID
    owner_email: str
    created_at: datetime
    shared_at: datetime


class SharedPageOut(BaseModel):
    items: list[SharedItemOut]
    next_cursor: str | None


# --- authenticated: public links ---------------------------------------------


class LinkCreateIn(BaseModel):
    allow_download: bool = True
    # Optional per-link password (argon2-hashed at rest; supplied per request
    # as ?pw= on the anonymous routes).
    password: SecretStr | None = Field(default=None, min_length=1, max_length=128)
    # Absolute expiry; absent = no expiry. Past timestamps are 422.
    expires_at: datetime | None = None


class LinkOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    allow_download: bool
    has_password: bool
    expires_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class LinkCreatedOut(LinkOut):
    """Creation response: the plaintext token exists ONLY here."""

    token: str
    url: str


class LinkPageOut(BaseModel):
    items: list[LinkOut]
    next_cursor: str | None


# --- anonymous: /s/{token} ----------------------------------------------------


class PublicLinkInfo(BaseModel):
    allow_download: bool
    has_password: bool
    expires_at: datetime | None


class PublicFolderOut(BaseModel):
    id: UUID
    name: str
    created_at: datetime


class PublicFileOut(BaseModel):
    id: UUID
    name: str
    mime_type: str
    size_bytes: int
    kind: PublicFileKindLiteral | None
    created_at: datetime
    # Absent when the link forbids downloads on a non-image (metadata only).
    url: str | None = None
    url_expires_in: int | None = None


class PublicEntryOut(BaseModel):
    """One child row in the anonymous folder listing (folders + files)."""

    type: SharedItemLiteral
    id: UUID
    name: str
    created_at: datetime
    mime_type: str | None = None
    size_bytes: int | None = None
    kind: PublicFileKindLiteral | None = None


class PublicRootOut(BaseModel):
    kind: SharedItemLiteral
    link: PublicLinkInfo
    folder: PublicFolderOut | None = None
    file: PublicFileOut | None = None


class PublicFolderContentsOut(BaseModel):
    folder: PublicFolderOut
    items: list[PublicEntryOut]
    next_cursor: str | None
