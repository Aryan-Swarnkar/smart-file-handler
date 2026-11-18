"""Phase 10 trash semantics: file trash/restore, the mixed trash listing,
and the DELETE /files split (pending hard delete vs completed soft delete).

Seeds use the Phase 4 authz helpers (direct DB inserts + in-process tokens);
quota columns are set explicitly where the assertion is about accounting.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, File, FileKind, FileStatus
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_folder,
)
from tests.authz_matrix.sharing_helpers import seed_file, walk


async def seed_sized_file(
    db: AsyncSession,
    owner_id: uuid.UUID,
    *,
    folder_id: uuid.UUID | None,
    size_bytes: int,
    status: FileStatus = FileStatus.DONE,
    deleted_at: datetime | None = None,
    created_at: datetime | None = None,
) -> File:
    file = File(
        user_id=owner_id,
        folder_id=folder_id,
        original_name=f"file-{uuid.uuid4().hex[:8]}.bin",
        mime_type="application/octet-stream",
        size_bytes=size_bytes,
        storage_key=f"{owner_id}/{uuid.uuid4()}",
        status=status,
        kind=FileKind.OTHER if status is not FileStatus.PENDING_UPLOAD else None,
        deleted_at=deleted_at,
    )
    if created_at is not None:
        file.created_at = created_at
    db.add(file)
    await db.flush()
    return file


async def test_file_trash_restore_lifecycle(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """Owner: trash → hidden from /files, still readable + presigned, rename
    422, restore → visible and mutable again. Stranger: 404 throughout."""
    file = await seed_file(db, tree.owner.id, tree.target.id, "report.pdf")
    await commit(db)
    owner = headers_for(tree.owner)
    stranger = headers_for(tree.stranger)

    resp = await client.post(f"/files/{file.id}/trash", headers=owner)
    assert resp.status_code == 204, resp.text

    listed = await walk(client, "/files", headers=owner)
    assert str(file.id) not in listed

    detail = await client.get(f"/files/{file.id}", headers=owner)
    assert detail.status_code == 200, detail.text
    assert detail.json()["id"] == str(file.id)
    assert detail.json()["url"]

    assert (await client.get(f"/files/{file.id}", headers=stranger)).status_code == 404
    assert (
        await client.post(f"/files/{file.id}/trash", headers=stranger)
    ).status_code == 404
    assert (
        await client.post(f"/files/{file.id}/restore", headers=stranger)
    ).status_code == 404

    rename = await client.patch(
        f"/files/{file.id}", headers=owner, json={"original_name": "renamed.pdf"}
    )
    assert rename.status_code == 422, rename.text
    assert rename.json()["error"]["code"] == "trashed"

    # Idempotent re-trash: no second audit row.
    assert (
        await client.post(f"/files/{file.id}/trash", headers=owner)
    ).status_code == 204

    restore = await client.post(f"/files/{file.id}/restore", headers=owner)
    assert restore.status_code == 204, restore.text
    assert str(file.id) in await walk(client, "/files", headers=owner)

    rename = await client.patch(
        f"/files/{file.id}", headers=owner, json={"original_name": "renamed.pdf"}
    )
    assert rename.status_code == 200, rename.text
    assert rename.json()["original_name"] == "renamed.pdf"


async def test_trash_listing_is_top_level_only_and_keyset_paginated(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """A nested trashed item belongs to its ancestor's trash entry. The mixed
    folder/file timeline walks with limit=1 without duplicates."""
    owner = headers_for(tree.owner)
    parent = await seed_folder(db, tree.owner.id, parent_id=tree.root.id, name="parent")
    inner = await seed_folder(
        db, tree.owner.id, parent_id=parent.id, name="inner"
    )
    top_file = await seed_file(db, tree.owner.id, tree.root.id, "top.bin")
    nested_file = await seed_file(db, tree.owner.id, inner.id, "nested.bin")
    await commit(db)

    # Trash the deepest item first, then its ancestor. The file is a
    # top-level trash item until the folder enters the trash.
    assert (
        await client.post(f"/files/{nested_file.id}/trash", headers=owner)
    ).status_code == 204
    assert (
        await client.post(f"/folders/{parent.id}/trash", headers=owner)
    ).status_code == 204
    assert (
        await client.post(f"/files/{top_file.id}/trash", headers=owner)
    ).status_code == 204

    first = await client.get("/trash", headers=owner, params={"limit": 1})
    assert first.status_code == 200, first.text
    body = first.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["type"] == "file"
    assert body["items"][0]["id"] == str(top_file.id)
    assert body["next_cursor"]

    rest = await walk(client, "/trash", headers=owner, params={"limit": 1})
    assert rest == [str(top_file.id), str(parent.id)]
    assert str(nested_file.id) not in rest

    # Restoring the folder surfaces the file it was hiding.
    assert (
        await client.post(f"/folders/{parent.id}/restore", headers=owner)
    ).status_code == 204
    after = await walk(client, "/trash", headers=owner)
    assert set(after) == {str(top_file.id), str(nested_file.id)}


async def test_restore_under_trashed_folder_422_then_succeeds(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    file = await seed_file(db, tree.owner.id, tree.target.id, "inside.bin")
    await commit(db)

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    assert (
        await client.post(f"/folders/{tree.target.id}/trash", headers=owner)
    ).status_code == 204

    blocked = await client.post(f"/files/{file.id}/restore", headers=owner)
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["error"]["code"] == "parent_trashed"

    assert (
        await client.post(f"/folders/{tree.target.id}/restore", headers=owner)
    ).status_code == 204
    assert (
        await client.post(f"/files/{file.id}/restore", headers=owner)
    ).status_code == 204


async def test_trashing_live_file_inside_trashed_folder_is_422(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    file = await seed_file(db, tree.owner.id, tree.target.id, "live.bin")
    await commit(db)
    assert (
        await client.post(f"/folders/{tree.target.id}/trash", headers=owner)
    ).status_code == 204

    resp = await client.post(f"/files/{file.id}/trash", headers=owner)
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "trashed"


async def test_delete_completed_file_trashes_and_keeps_quota(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner_user = tree.owner
    owner_user.storage_used_bytes = 500
    owner = headers_for(owner_user)
    file = await seed_sized_file(
        db, owner_user.id, folder_id=tree.target.id, size_bytes=123
    )
    await commit(db)

    assert (await client.delete(f"/files/{file.id}", headers=owner)).status_code == 204

    # Column-level read: the ORM object for this row is still in db's identity
    # map from the seed, so a full-entity select would return the stale copy.
    stored_deleted_at = (
        await db.execute(select(File.deleted_at).where(File.id == file.id))
    ).scalar_one()
    assert stored_deleted_at is not None
    await db.refresh(owner_user)
    assert owner_user.storage_used_bytes == 500  # charged until purge

    listed = await walk(client, "/trash", headers=owner)
    assert str(file.id) in listed

    # Idempotent: a second DELETE neither restores nor duplicates a row.
    assert (await client.delete(f"/files/{file.id}", headers=owner)).status_code == 204
    assert (
        await db.execute(
            select(func.count()).select_from(File).where(File.id == file.id)
        )
    ).scalar_one() == 1

    actions = (
        await db.execute(
            select(AuditLog.action).where(AuditLog.actor_id == owner_user.id)
        )
    ).scalars().all()
    assert actions.count("file.trashed") == 1


async def test_delete_pending_upload_hard_deletes_and_releases(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner_user = tree.owner
    owner_user.storage_used_bytes = 500
    owner = headers_for(owner_user)
    pending = await seed_sized_file(
        db,
        owner_user.id,
        folder_id=tree.root.id,
        size_bytes=200,
        status=FileStatus.PENDING_UPLOAD,
    )
    await commit(db)

    assert (
        await client.delete(f"/files/{pending.id}", headers=owner)
    ).status_code == 204

    assert (
        await db.execute(select(File).where(File.id == pending.id))
    ).scalar_one_or_none() is None
    await db.refresh(owner_user)
    assert owner_user.storage_used_bytes == 300

    actions = (
        await db.execute(
            select(AuditLog.action).where(
                AuditLog.actor_id == owner_user.id,
                AuditLog.action == "file.deleted",
            )
        )
    ).scalars().all()
    assert actions == ["file.deleted"]


async def test_trash_pending_upload_discards_instead_of_retaining(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """A pending row holds a quota reservation with no bytes behind it, so
    trashing it discards it at once rather than parking the charge for 30
    days."""
    owner_user = tree.owner
    owner_user.storage_used_bytes = 500
    owner = headers_for(owner_user)
    pending = await seed_sized_file(
        db,
        owner_user.id,
        folder_id=tree.root.id,
        size_bytes=250,
        status=FileStatus.PENDING_UPLOAD,
    )
    await commit(db)

    resp = await client.post(f"/files/{pending.id}/trash", headers=owner)
    assert resp.status_code == 204, resp.text
    assert (
        await db.execute(select(File.id).where(File.id == pending.id))
    ).scalar_one_or_none() is None
    await db.refresh(owner_user)
    assert owner_user.storage_used_bytes == 250
    assert str(pending.id) not in await walk(client, "/trash", headers=owner)


async def test_top_level_file_trash_restore(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """folder_id NULL exercises the empty-chain branches."""
    owner = headers_for(tree.owner)
    file = await seed_file(db, tree.owner.id, None, "root.bin")
    await commit(db)

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    assert str(file.id) in await walk(client, "/trash", headers=owner)
    assert (await client.post(f"/files/{file.id}/restore", headers=owner)).status_code == 204
    assert str(file.id) in await walk(client, "/files", headers=owner)


async def test_files_listing_hides_rows_inside_trashed_folders(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    live = await seed_file(db, tree.owner.id, tree.target.id, "live.bin")
    await commit(db)
    assert str(live.id) in await walk(client, "/files", headers=owner)

    assert (
        await client.post(f"/folders/{tree.target.id}/trash", headers=owner)
    ).status_code == 204
    assert str(live.id) not in await walk(client, "/files", headers=owner)

    # Search must agree with the listing (Phase 9's trashed-subtree rule).
    hits = await client.get("/search", headers=owner, params={"q": "live.bin"})
    assert hits.status_code == 200, hits.text
    assert hits.json()["items"] == []


async def test_malformed_trash_cursor_422(
    client: AsyncClient, tree: Tree
) -> None:
    resp = await client.get(
        "/trash", headers=headers_for(tree.owner), params={"cursor": "garbage"}
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "bad_cursor"


async def test_trash_requires_auth(client: AsyncClient) -> None:
    assert (await client.get("/trash")).status_code == 401
    assert (
        await client.delete(f"/trash/file/{uuid.uuid4()}")
    ).status_code == 401


async def test_old_trash_timestamp_is_what_retention_measures(
    db: AsyncSession, client: AsyncClient, tree: Tree
) -> None:
    """deleted_at is the retention clock (set at trash time, never touched by
    restore), so the sweeper's 30-day window has a stable input."""
    owner = headers_for(tree.owner)
    file = await seed_file(db, tree.owner.id, tree.root.id, "aged.bin")
    file.deleted_at = datetime.now(UTC) - timedelta(days=40)
    await commit(db)

    listing = await client.get("/trash", headers=owner)
    assert listing.status_code == 200, listing.text
    item = next(i for i in listing.json()["items"] if i["id"] == str(file.id))
    assert item["deleted_at"].startswith(
        (datetime.now(UTC) - timedelta(days=40)).date().isoformat()
    )
