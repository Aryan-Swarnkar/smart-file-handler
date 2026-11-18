"""Request/response models for the trash API (Phase 10)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

TrashItemTypeLiteral = Literal["folder", "file"]


class TrashItemOut(BaseModel):
    """One top-level trashed item. `name` is folder.name or file.original_name;
    `size_bytes` and `kind` are NULL for folders."""

    type: TrashItemTypeLiteral
    id: UUID
    name: str
    parent_id: UUID | None
    size_bytes: int | None
    kind: str | None
    deleted_at: datetime
    created_at: datetime


class TrashPageOut(BaseModel):
    items: list[TrashItemOut]
    next_cursor: str | None
