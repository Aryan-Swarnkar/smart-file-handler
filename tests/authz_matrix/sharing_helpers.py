"""Shared helpers for the Phase 8.5 sharing edge suites.

Kept separate from the Phase 8 files so the original contract tests stay
untouched: these helpers make the status of a seeded file explicit (the
anonymous visibility rule depends on it) and centralise the /s/ header
contract that the middleware now guarantees on every response.
"""

from __future__ import annotations

import uuid

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import File, FileKind, FileStatus

MIME_BY_KIND = {
    FileKind.IMAGE: "image/png",
    FileKind.PDF: "application/pdf",
    FileKind.OTHER: "application/octet-stream",
}


async def seed_file(
    db: AsyncSession,
    owner_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    name: str,
    kind: FileKind = FileKind.OTHER,
    *,
    status: FileStatus = FileStatus.DONE,
) -> File:
    file = File(
        user_id=owner_id,
        folder_id=folder_id,
        original_name=name,
        mime_type=MIME_BY_KIND[kind],
        size_bytes=123,
        storage_key=f"{owner_id}/{uuid.uuid4()}",
        kind=kind,
        status=status,
    )
    db.add(file)
    await db.flush()
    return file


async def create_link(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    folder_id: uuid.UUID | None = None,
    file_id: uuid.UUID | None = None,
    **body: object,
) -> Response:
    target = f"folders/{folder_id}" if folder_id else f"files/{file_id}"
    return await client.post(f"/{target}/links", headers=headers, json=body)


async def link_token(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    folder_id: uuid.UUID | None = None,
    file_id: uuid.UUID | None = None,
    **body: object,
) -> tuple[str, dict[str, object]]:
    resp = await create_link(
        client, headers, folder_id=folder_id, file_id=file_id, **body
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    return str(payload["token"]), payload


def assert_hardened(resp: Response) -> None:
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"


async def walk(
    client: AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, object] | None = None,
    key: str = "id",
) -> list[str]:
    """Follow next_cursor until it is None; fail loudly on a non-terminating
    or non-200 walk. Returns item ids (or another key) in server order."""
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(25):  # hard stop: 25 pages is far past any test fixture
        query = dict(params or {})
        if cursor is not None:
            query["cursor"] = cursor
        resp = await client.get(url, headers=headers, params=query)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        seen.extend(str(item[key]) for item in body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            return seen
    raise AssertionError("pagination did not terminate")
