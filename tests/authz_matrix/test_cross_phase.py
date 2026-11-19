"""Phase 10 battle-test: cross-phase interactions of trash/purge.

Each of these paths was built in a different phase, so nothing before this file
exercises them *together*: a purge must cascade the rows sharing/search created,
a trashed file must disappear from search, labels and public links at the same
instant, and the audit trail must stay exactly one row per real state change.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AuditLog,
    File,
    FileKind,
    FileLabel,
    FileStatus,
    Folder,
    Label,
    LabelKind,
    Outbox,
    Permission,
    PermissionRole,
    ShareLink,
    User,
)
from app.services.access_service import AccessService
from app.services.storage_service import StorageService
from app.workers.sweepers import _enqueue_expired_trash
from app.workers.tasks import _purge_file, _purge_folder
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_folder,
    seed_grant,
)
from tests.authz_matrix.sharing_helpers import link_token, walk


def _file(
    owner_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    name: str,
    *,
    size_bytes: int = 123,
    status: FileStatus = FileStatus.DONE,
    deleted_at: datetime | None = None,
) -> File:
    return File(
        user_id=owner_id,
        folder_id=folder_id,
        original_name=name,
        mime_type="text/plain",
        size_bytes=size_bytes,
        storage_key=f"{owner_id}/{uuid.uuid4()}.txt",
        kind=FileKind.OTHER,
        status=status,
        deleted_at=deleted_at,
    )


async def _audit(db: AsyncSession, action: str, key: str, value: uuid.UUID) -> list[AuditLog]:
    rows = (await db.execute(select(AuditLog).where(AuditLog.action == action))).scalars()
    return [row for row in rows if row.details.get(key) == str(value)]


async def _purge_events(
    db: AsyncSession, event_type: str, key: str, value: uuid.UUID
) -> list[Outbox]:
    return list(
        (
            await db.execute(
                select(Outbox).where(
                    Outbox.event_type == event_type,
                    Outbox.payload[key].astext == str(value),
                )
            )
        ).scalars()
    )


async def _count(db: AsyncSession, model: Any, column: Any, value: Any) -> int:
    return int(
        (
            await db.execute(select(func.count()).select_from(model).where(column == value))
        ).scalar_one()
    )


# --- trash vs search ------------------------------------------------------------


async def test_trashed_file_leaves_search_and_returns_on_restore(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    # Plain words, not "zebra-report.txt": the generated tsvector tokenizes a
    # hyphenated name as ONE lexeme, so no partial query matches it (the
    # Phase 9 suite documents the same FTS semantics).
    file = _file(tree.owner.id, tree.target.id, "zebra quarterly report.txt")
    db.add(file)
    await commit(db)

    async def hits() -> set[str]:
        resp = await client.get("/search", params={"q": "zebra"}, headers=owner)
        assert resp.status_code == 200, resp.text
        return {item["id"] for item in resp.json()["items"]}

    assert str(file.id) in await hits()

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    assert str(file.id) not in await hits()

    assert (await client.post(f"/files/{file.id}/restore", headers=owner)).status_code == 204
    assert str(file.id) in await hits()


async def test_trashing_a_folder_removes_its_subtree_from_search(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    deep = await seed_folder(db, tree.owner.id, parent_id=tree.target.id, name="deep")
    file = _file(tree.owner.id, deep.id, "walrus memo.txt")
    db.add(file)
    await commit(db)

    resp = await client.get("/search", params={"q": "walrus"}, headers=owner)
    assert str(file.id) in {item["id"] for item in resp.json()["items"]}

    assert (await client.post(f"/folders/{tree.target.id}/trash", headers=owner)).status_code == 204
    resp = await client.get("/search", params={"q": "walrus"}, headers=owner)
    assert resp.json()["items"] == []


# --- purge vs sharing / links / labels -----------------------------------------


async def test_purge_cascades_grants_links_and_label_associations(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner_user, stranger = tree.owner, tree.stranger
    owner = headers_for(owner_user)
    file = _file(owner_user.id, tree.target.id, "purgeme.txt")
    db.add(file)
    await db.flush()
    label = Label(user_id=owner_user.id, name="battle-label", kind=LabelKind.THING)
    db.add(label)
    await db.flush()
    db.add(FileLabel(file_id=file.id, label_id=label.id, confidence=0.9))
    await seed_grant(db, stranger.id, PermissionRole.VIEWER, file)
    await commit(db)
    token, _ = await link_token(client, owner, file_id=file.id)
    assert (await client.get(f"/files/{file.id}", headers=headers_for(stranger))).status_code == 200

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    # Trash already kills the public link and the grantee's view...
    assert (await client.get(f"/s/{token}")).status_code == 404
    # ...restore revives the link (the Phase 8.5 decision)...
    assert (await client.post(f"/files/{file.id}/restore", headers=owner)).status_code == 204
    assert (await client.get(f"/s/{token}")).status_code == 200

    # ...and the purge is the point of no return.
    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    assert (await client.delete(f"/trash/file/{file.id}", headers=owner)).status_code == 202
    await _purge_file(file.id)

    assert await _count(db, File, File.id, file.id) == 0
    assert await _count(db, Permission, Permission.file_id, file.id) == 0
    assert await _count(db, ShareLink, ShareLink.file_id, file.id) == 0
    assert await _count(db, FileLabel, FileLabel.file_id, file.id) == 0
    assert await _count(db, Label, Label.id, label.id) == 1  # labels are reusable
    assert (await client.get(f"/s/{token}")).status_code == 404
    assert (await client.get(f"/files/{file.id}", headers=headers_for(stranger))).status_code == 404


async def test_purged_folder_removes_the_grantees_shared_entry(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    stranger = headers_for(tree.stranger)
    await seed_grant(db, tree.stranger.id, PermissionRole.VIEWER, tree.target)
    await commit(db)

    shared = await client.get("/shared-with-me", headers=stranger)
    assert str(tree.target.id) in {item["id"] for item in shared.json()["items"]}

    owner = headers_for(tree.owner)
    assert (await client.post(f"/folders/{tree.target.id}/trash", headers=owner)).status_code == 204
    shared = await client.get("/shared-with-me", headers=stranger)
    assert str(tree.target.id) not in {item["id"] for item in shared.json()["items"]}

    assert (
        await client.delete(f"/trash/folder/{tree.target.id}", headers=owner)
    ).status_code == 202
    await _purge_folder(tree.target.id)

    assert await _count(db, Folder, Folder.id, tree.target.id) == 0
    assert await _count(db, Permission, Permission.folder_id, tree.target.id) == 0
    shared = await client.get("/shared-with-me", headers=stranger)
    assert shared.json()["items"] == []
    assert (await client.get(f"/folders/{tree.target.id}", headers=stranger)).status_code == 404


# --- access + audit --------------------------------------------------------------


async def test_grantee_cannot_trash_restore_or_purge(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    editor = headers_for(tree.stranger)
    owner = headers_for(tree.owner)
    file = _file(tree.owner.id, tree.target.id, "granted.txt")
    db.add(file)
    await db.flush()
    await seed_grant(db, tree.stranger.id, PermissionRole.EDITOR, file)
    await commit(db)

    assert (await client.post(f"/files/{file.id}/trash", headers=editor)).status_code == 404
    assert (await client.delete(f"/files/{file.id}", headers=editor)).status_code == 404

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    assert (await client.post(f"/files/{file.id}/restore", headers=editor)).status_code == 404
    assert (await client.delete(f"/trash/file/{file.id}", headers=editor)).status_code == 404

    assert await _purge_events(db, "file.purge", "file_id", file.id) == []
    assert await _audit(db, "file.purged", "file_id", file.id) == []


async def test_trash_restore_audit_is_one_row_per_real_change(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    stranger = headers_for(tree.stranger)
    file = _file(tree.owner.id, tree.target.id, "audited.txt")
    db.add(file)
    await commit(db)

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    assert (await client.post(f"/files/{file.id}/trash", headers=stranger)).status_code == 404
    assert len(await _audit(db, "file.trashed", "file_id", file.id)) == 1

    assert (await client.post(f"/files/{file.id}/restore", headers=owner)).status_code == 204
    assert (await client.post(f"/files/{file.id}/restore", headers=owner)).status_code == 204
    assert len(await _audit(db, "file.restored", "file_id", file.id)) == 1


async def test_parallel_trash_and_restore_write_one_audit_row_each(
    client: AsyncClient,
    db: AsyncSession,
    tree: Tree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trash/restore are read-then-write, so overlapping requests would each
    pass the "already trashed?" check and each write an audit row for ONE
    state change. The per-item advisory lock serializes them; the injected
    delay makes the pre-fix window deterministic."""
    owner = headers_for(tree.owner)
    file = _file(tree.owner.id, tree.target.id, "parallel-audit.txt")
    folder = await seed_folder(db, tree.owner.id, parent_id=tree.root.id, name="p-audit")
    db.add(file)
    await commit(db)

    original_file = AccessService.resolve_file_access
    original_folder = AccessService.resolve_folder_access

    async def slow_file(self: AccessService, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.05)
        return await original_file(self, *args, **kwargs)

    async def slow_folder(self: AccessService, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.05)
        return await original_folder(self, *args, **kwargs)

    monkeypatch.setattr(AccessService, "resolve_file_access", slow_file)
    monkeypatch.setattr(AccessService, "resolve_folder_access", slow_folder)

    trashes = await asyncio.gather(
        *(client.post(f"/files/{file.id}/trash", headers=owner) for _ in range(6))
    )
    assert [r.status_code for r in trashes] == [204] * 6
    assert len(await _audit(db, "file.trashed", "file_id", file.id)) == 1

    restores = await asyncio.gather(
        *(client.post(f"/files/{file.id}/restore", headers=owner) for _ in range(6))
    )
    assert [r.status_code for r in restores] == [204] * 6
    assert len(await _audit(db, "file.restored", "file_id", file.id)) == 1

    folder_trashes = await asyncio.gather(
        *(client.post(f"/folders/{folder.id}/trash", headers=owner) for _ in range(6))
    )
    assert [r.status_code for r in folder_trashes] == [204] * 6
    assert len(await _audit(db, "folder.trashed", "folder_id", folder.id)) == 1

    folder_restores = await asyncio.gather(
        *(client.post(f"/folders/{folder.id}/restore", headers=owner) for _ in range(6))
    )
    assert [r.status_code for r in folder_restores] == [204] * 6
    assert len(await _audit(db, "folder.restored", "folder_id", folder.id)) == 1


async def test_login_audit_is_success_only_and_minimal(
    client: AsyncClient, db: AsyncSession
) -> None:
    email = f"battle-login-{uuid.uuid4().hex[:10]}@example.com"
    password = "battle-test-pass-1"
    reg = await client.post("/auth/register", json={"email": email, "password": password})
    assert reg.status_code == 201, reg.text
    user_id = (await db.execute(select(User.id).where(User.email == email))).scalar_one()
    assert await _count(db, AuditLog, AuditLog.actor_id, user_id) == 0

    bad = await client.post("/auth/login", json={"email": email, "password": "definitely-wrong-2"})
    assert bad.status_code == 401
    assert await _count(db, AuditLog, AuditLog.actor_id, user_id) == 0

    good = await client.post("/auth/login", json={"email": email, "password": password})
    assert good.status_code == 200, good.text
    rows = (await db.execute(select(AuditLog).where(AuditLog.actor_id == user_id))).scalars().all()
    assert [row.action for row in rows] == ["auth.login"]
    details = rows[0].details
    assert set(details) == {"ip", "family_id"}
    assert email not in json.dumps(details)
    assert password not in json.dumps(details)

    refreshed = await client.post(
        "/auth/refresh", json={"refresh_token": good.json()["refresh_token"]}
    )
    assert refreshed.status_code == 200, refreshed.text
    assert await _count(db, AuditLog, AuditLog.actor_id, user_id) == 1


# --- gates around a trashed subtree ---------------------------------------------


async def test_delete_inside_a_trashed_folder_is_a_state_conflict_not_404(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    editor = headers_for(tree.stranger)
    file = _file(tree.owner.id, tree.target.id, "inside.txt")
    db.add(file)
    await seed_grant(db, tree.stranger.id, PermissionRole.EDITOR, tree.target)
    await commit(db)

    assert (await client.post(f"/folders/{tree.target.id}/trash", headers=owner)).status_code == 204

    resp = await client.delete(f"/files/{file.id}", headers=owner)
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "trashed"
    assert (await client.delete(f"/files/{file.id}", headers=editor)).status_code == 404
    resp = await client.post(f"/files/{file.id}/trash", headers=owner)
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "trashed"

    assert (
        await client.post(f"/folders/{tree.target.id}/restore", headers=owner)
    ).status_code == 204
    assert (await client.delete(f"/files/{file.id}", headers=owner)).status_code == 204


async def test_uploads_and_folder_creation_are_blocked_under_a_trashed_folder(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    editor = headers_for(tree.stranger)
    await seed_grant(db, tree.stranger.id, PermissionRole.EDITOR, tree.target)
    await commit(db)
    assert (await client.post(f"/folders/{tree.target.id}/trash", headers=owner)).status_code == 204

    body = {
        "filename": "blocked.txt",
        "content_type": "text/plain",
        "size": 12,
        "folder_id": str(tree.target.id),
    }
    owner_init = await client.post("/files/init", headers=owner, json=body)
    assert owner_init.status_code == 422
    assert owner_init.json()["error"]["code"] == "trashed"
    assert (await client.post("/files/init", headers=editor, json=body)).status_code == 404

    folder_body = {"name": "blocked", "parent_id": str(tree.target.id)}
    owner_create = await client.post("/folders", headers=owner, json=folder_body)
    assert owner_create.status_code == 422
    assert owner_create.json()["error"]["code"] == "trashed"
    assert (await client.post("/folders", headers=editor, json=folder_body)).status_code == 404


# --- listing edges ---------------------------------------------------------------


async def test_trash_pagination_is_stable_on_tied_timestamps(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """All four items share `deleted_at`, so the (type, id) tie-break alone
    decides order — a one-item page must still visit each exactly once."""
    owner = headers_for(tree.owner)
    tied = datetime.now(UTC) - timedelta(hours=1)
    folders = [
        await seed_folder(db, tree.owner.id, parent_id=tree.root.id, name="tie") for _ in range(2)
    ]
    files = []
    for _ in range(2):
        row = _file(tree.owner.id, tree.root.id, "tie", deleted_at=tied)
        db.add(row)
        files.append(row)
    for folder in folders:
        folder.deleted_at = tied
    await commit(db)

    # Trash lists newest first, and equal timestamps fall back to
    # item_type DESC ('folder' > 'file') then id DESC.
    expected = [str(f.id) for f in sorted(folders, key=lambda f: f.id, reverse=True)] + [
        str(f.id) for f in sorted(files, key=lambda f: f.id, reverse=True)
    ]
    seen = await walk(client, "/trash", headers=owner, params={"limit": 1})
    assert seen == expected
    assert len(set(seen)) == 4


async def test_label_listing_ties_by_id_and_counts_follow_trash_and_purge(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner_user = tree.owner
    owner = headers_for(owner_user)
    thing = Label(user_id=owner_user.id, name="alpha", kind=LabelKind.THING)
    topic = Label(user_id=owner_user.id, name="alpha", kind=LabelKind.DOC_TOPIC)
    db.add_all([thing, topic])
    await db.flush()
    file = _file(owner_user.id, tree.target.id, "labeled.txt")
    db.add(file)
    await db.flush()
    for label in (thing, topic):
        db.add(FileLabel(file_id=file.id, label_id=label.id, confidence=0.8))
    await commit(db)

    expected = [str(row.id) for row in sorted([thing, topic], key=lambda row: row.id)]
    assert await walk(client, "/labels", headers=owner, params={"limit": 1}) == expected

    labels = await client.get("/labels", headers=owner, params={"limit": 100})
    assert {row["file_count"] for row in labels.json()["items"]} == {1}

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    labels = await client.get("/labels", headers=owner, params={"limit": 100})
    assert {row["file_count"] for row in labels.json()["items"]} == {0}

    assert (await client.delete(f"/trash/file/{file.id}", headers=owner)).status_code == 202
    await _purge_file(file.id)
    labels = await client.get("/labels", headers=owner, params={"limit": 100})
    assert {row["file_count"] for row in labels.json()["items"]} == {0}
    assert len(labels.json()["items"]) == 2  # labels outlive their files


async def test_trash_does_not_delete_the_object_until_the_purge(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    file = _file(tree.owner.id, tree.target.id, "bytes.bin")
    db.add(file)
    await commit(db)
    storage = StorageService()
    await storage.start()
    try:
        await storage.put_bytes(file.storage_key, b"still-here")
    finally:
        await storage.close()

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    detail = await client.get(f"/files/{file.id}", headers=owner)
    assert detail.status_code == 200
    async with AsyncClient() as real:
        assert (await real.get(detail.json()["url"])).status_code == 200


# --- retention boundary ----------------------------------------------------------


async def test_retention_window_boundary_is_strict(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.config import get_settings

    retention = get_settings().TRASH_RETENTION_DAYS
    inside = _file(
        tree.owner.id,
        tree.root.id,
        "recent.bin",
        deleted_at=datetime.now(UTC) - timedelta(days=retention - 1),
    )
    outside = _file(
        tree.owner.id,
        tree.root.id,
        "ancient.bin",
        deleted_at=datetime.now(UTC) - timedelta(days=retention + 1),
    )
    db.add_all([inside, outside])
    await commit(db)

    engine = create_async_engine(get_settings().DATABASE_URL, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        await _enqueue_expired_trash(factory)
    finally:
        await engine.dispose()

    assert await _purge_events(db, "file.purge", "file_id", inside.id) == []
    assert len(await _purge_events(db, "file.purge", "file_id", outside.id)) == 1
