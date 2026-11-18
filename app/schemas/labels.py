"""Request/response models for the labels browse API (Phase 10)."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.schemas.files import FileOut

LabelKindLiteral = Literal["thing", "doc_topic"]


class LabelOut(BaseModel):
    id: UUID
    name: str
    kind: LabelKindLiteral
    file_count: int


class LabelPageOut(BaseModel):
    items: list[LabelOut]
    next_cursor: str | None


class LabelFilesPageOut(BaseModel):
    items: list[FileOut]
    next_cursor: str | None
