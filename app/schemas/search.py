"""Response models for GET /search (Phase 9).

Metadata only: a hit is a *pointer* to a file, and the presigned URL stays
behind GET /files/{id} (which re-checks access when the bytes are actually
requested). Documented decision — no `ts_headline` snippets either: the
highlight pass is a second full scan and the frozen web UI has no place for
it.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from app.schemas.files import FileKindLiteral


class SearchItemOut(BaseModel):
    id: UUID
    name: str
    kind: FileKindLiteral | None
    mime_type: str
    size_bytes: int
    folder_id: UUID | None
    created_at: datetime
    # ts_rank_cd of the hit, 0.0 for filter-only browsing and trigram-only
    # rows. Kept in the payload: the UI may want to explain its ordering.
    rank: float


class SearchPageOut(BaseModel):
    items: list[SearchItemOut]
    next_cursor: str | None
