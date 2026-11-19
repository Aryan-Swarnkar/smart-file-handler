"""Phase 10 permanent delete (purge): API requests → outbox → worker batches.

The API only records intent (202 + `file.purge` / `folder.purge`); the worker
deletes rows, releases quota and writes `storage.delete` events in the SAME
transaction. These tests drive the worker internals directly (no broker) and
verify the invariants the spec calls out:

- a folder with thousands of files survives a worker restart and finishes
  with exact quota accounting;
- no deleted DB row exists without its storage cleanup event, and no row
  (deleted or live) loses its object silently;
- restored targets survive a stale purge request;
- the retention sweeper enqueues only expired top-level items.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db.models import (
    AuditLog,
    File,
    FileKind,
    FileStatus,
    Folder,
    Outbox,
    User,
)
from app.repositories.outbox import OutboxRepository
from app.workers.sweepers import _enqueue_expired_trash
from app.workers.tasks import _purge_file, _purge_folder
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_folder,
)
from tests.authz_matrix.sharing_helpers import seed_file


async def _used(db: AsyncSession, user_id: uuid.UUID) -> int:
    return (
        await db.execute(select(User.storage_used_bytes).where(User.id == user_id))
    ).scalar_one()


def _factory() -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(get_settings().DATABASE_URL, poolclass=NullPool)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _storage_delete_events(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(Outbox.payload).where(Outbox.event_type == "storage.delete")
        )
    ).scalars().all()
    return [dict(row) for row in rows]


async def _events_for(
    db: AsyncSession, event_type: str, key: str, value: uuid.UUID
) -> list[Outbox]:
    return list(
        (
            await db.execute(
                select(Outbox)
                .where(
                    Outbox.event_type == event_type,
                    Outbox.payload[key].astext == str(value),
                )
                .order_by(Outbox.id)
            )
        )
        .scalars()
        .all()
    )


async def test_parallel_purge_requests_write_one_event_and_one_audit(
    client: AsyncClient,
    db: AsyncSession,
    tree: Tree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The API's idempotency check is read-then-insert: without serialization
    two overlapping DELETE /trash requests both see "no unpublished event" and
    each writes an event + `*.purged` audit row for ONE user action. A slow
    read makes the window deterministic."""
    owner = headers_for(tree.owner)
    file = await seed_file(db, tree.owner.id, tree.target.id, "parallel.bin")
    file.deleted_at = datetime.now(UTC)
    await commit(db)

    original = OutboxRepository.has_unpublished_event

    async def slow_check(self: Any, **kwargs: Any) -> bool:
        await asyncio.sleep(0.05)
        return await original(self, **kwargs)

    monkeypatch.setattr(OutboxRepository, "has_unpublished_event", slow_check)

    responses = await asyncio.gather(
        *(client.delete(f"/trash/file/{file.id}", headers=owner) for _ in range(6))
    )

    assert [r.status_code for r in responses] == [202] * 6
    assert len(await _events_for(db, "file.purge", "file_id", file.id)) == 1
    audit = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.actor_id == tree.owner.id,
                AuditLog.action == "file.purged",
            )
        )
    ).scalars().all()
    assert [a.details["file_id"] for a in audit] == [str(file.id)]


async def test_purge_file_releases_quota_and_emits_storage_delete(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner_user = tree.owner
    owner_user.storage_used_bytes = 123
    owner = headers_for(owner_user)
    file = await seed_file(db, owner_user.id, tree.target.id, "gone.bin")
    file.size_bytes = 123
    file.deleted_at = datetime.now(UTC)
    await commit(db)

    resp = await client.delete(f"/trash/file/{file.id}", headers=owner)
    assert resp.status_code == 202, resp.text
    events = await _events_for(db, "file.purge", "file_id", file.id)
    assert len(events) == 1
    assert events[0].payload["owner_id"] == str(owner_user.id)

    audit = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.actor_id == owner_user.id,
                AuditLog.action == "file.purged",
            )
        )
    ).scalars().all()
    assert [a.details["file_id"] for a in audit] == [str(file.id)]

    await _purge_file(file.id)

    assert (
        await db.execute(select(File).where(File.id == file.id))
    ).scalar_one_or_none() is None
    assert await _used(db, owner_user.id) == 0

    deletes = [
        e
        for e in await _storage_delete_events(db)
        if e.get("file_id") == str(file.id)
    ]
    assert len(deletes) == 1
    assert deletes[0]["storage_key"] == file.storage_key


async def test_purge_quarantined_file_does_not_release_twice(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """Quarantine released the reservation; its purge must not release the
    same bytes again (size_bytes is still the original number)."""
    owner_user = tree.owner
    owner_user.storage_used_bytes = 0  # quarantine already released
    owner = headers_for(owner_user)
    file = await seed_file(
        db,
        owner_user.id,
        tree.target.id,
        "infected.bin",
        status=FileStatus.QUARANTINED,
    )
    file.deleted_at = datetime.now(UTC)
    await commit(db)

    assert (await client.delete(f"/trash/file/{file.id}", headers=owner)).status_code == 202
    await _purge_file(file.id)
    assert await _used(db, owner_user.id) == 0


async def test_purge_requests_are_owner_only_and_idempotent(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    stranger = headers_for(tree.stranger)
    file = await seed_file(db, tree.owner.id, tree.root.id, "mine.bin")
    file.deleted_at = datetime.now(UTC)
    live = await seed_file(db, tree.owner.id, tree.root.id, "live.bin")
    await commit(db)

    assert (await client.delete(f"/trash/file/{file.id}", headers=stranger)).status_code == 404
    assert (await client.delete(f"/trash/file/{file.id}", headers=owner)).status_code == 202
    assert (await client.delete(f"/trash/file/{file.id}", headers=owner)).status_code == 202
    assert len(await _events_for(db, "file.purge", "file_id", file.id)) == 1

    # A live file is not a trashed item, so it cannot be purged.
    assert (await client.delete(f"/trash/file/{live.id}", headers=owner)).status_code == 404
    assert (await client.delete(f"/trash/folder/{tree.root.id}", headers=owner)).status_code == 404
    assert (await client.delete(f"/trash/file/{uuid.uuid4()}", headers=owner)).status_code == 404


async def test_nested_trash_item_cannot_be_purged_alone(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    child = await seed_folder(db, tree.owner.id, parent_id=tree.target.id, name="child")
    file = await seed_file(db, tree.owner.id, child.id, "nested.bin")
    file.deleted_at = datetime.now(UTC)
    assert (await client.post(f"/folders/{tree.target.id}/trash", headers=owner)).status_code == 204
    await commit(db)

    assert (await client.delete(f"/trash/file/{file.id}", headers=owner)).status_code == 404
    assert (await client.delete(f"/trash/folder/{child.id}", headers=owner)).status_code == 404

    # The top-level folder can be purged, and that takes both with it.
    purge = await client.delete(f"/trash/folder/{tree.target.id}", headers=owner)
    assert purge.status_code == 202
    await _purge_folder(tree.target.id)
    assert (
        await db.execute(select(Folder).where(Folder.id == tree.target.id))
    ).scalar_one_or_none() is None
    assert (
        await db.execute(select(File).where(File.id == file.id))
    ).scalar_one_or_none() is None


async def test_purge_folder_5k_files_resumes_after_worker_restart(
    client: AsyncClient,
    db: AsyncSession,
    tree: Tree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The spec's headline durability case: 5,000 files, batches of 200, a
    worker kill in the middle, then a redelivery that finishes the job with
    exact quota and one storage.delete event per deleted row."""
    from app.repositories import trash as trash_repo

    owner_user = tree.owner
    total = 5_000
    owner_user.storage_used_bytes = total  # 1 byte per file
    folder = await seed_folder(db, tree.owner.id, parent_id=tree.root.id, name="bulk")
    sub = await seed_folder(db, tree.owner.id, parent_id=folder.id, name="sub")

    ids: list[uuid.UUID] = []
    keys: dict[uuid.UUID, str] = {}
    rows: list[dict[str, Any]] = []
    for index in range(total):
        file_id = uuid.uuid4()
        ids.append(file_id)
        key = f"{owner_user.id}/{file_id}"
        keys[file_id] = key
        rows.append(
            {
                "id": file_id,
                "user_id": owner_user.id,
                "folder_id": sub.id if index % 100 == 0 else folder.id,
                "original_name": f"bulk-{index:05d}.bin",
                "mime_type": "application/octet-stream",
                "size_bytes": 1,
                "storage_key": key,
                "status": FileStatus.DONE,
                "kind": FileKind.OTHER,
            }
        )
    await db.execute(insert(File), rows)
    await db.execute(
        update(Folder).where(Folder.id == folder.id).values(deleted_at=datetime.now(UTC))
    )
    await commit(db)
    assert await _used(db, owner_user.id) == total

    owner = headers_for(owner_user)
    assert (await client.delete(f"/trash/folder/{folder.id}", headers=owner)).status_code == 202

    monkeypatch.setenv("PURGE_BATCH_SIZE", "200")
    get_settings.cache_clear()

    original = trash_repo.TrashRepository.delete_files_in_subtree_batch
    calls = 0

    async def fail_midway(self: Any, **kwargs: Any) -> list[Any]:
        nonlocal calls
        calls += 1
        if calls == 5:
            raise RuntimeError("simulated worker kill")
        return await original(self, **kwargs)

    monkeypatch.setattr(
        trash_repo.TrashRepository, "delete_files_in_subtree_batch", fail_midway
    )

    with pytest.raises(RuntimeError, match="simulated worker kill"):
        await _purge_folder(folder.id)

    remaining = (
        await db.execute(
            select(func.count())
            .select_from(File)
            .where(File.folder_id.in_([folder.id, sub.id]))
        )
    ).scalar_one()
    assert 0 < remaining < total  # partial progress committed
    # One byte per file: the quota still holds exactly the remaining rows.
    assert await _used(db, owner_user.id) == remaining
    assert (
        await db.execute(select(Folder).where(Folder.id == folder.id))
    ).scalar_one_or_none() is not None  # folder row goes last

    # "Redelivery": the process restarts with the patched method gone.
    monkeypatch.setattr(
        trash_repo.TrashRepository,
        "delete_files_in_subtree_batch",
        original,
    )
    await _purge_folder(folder.id)

    left = (
        await db.execute(
            select(func.count()).select_from(File).where(File.user_id == owner_user.id)
        )
    ).scalar_one()
    assert left == 0
    assert await _used(db, owner_user.id) == 0
    assert (
        await db.execute(select(Folder).where(Folder.id == folder.id))
    ).scalar_one_or_none() is None

    deletes = await _storage_delete_events(db)
    id_set = {str(i) for i in ids}
    related = [e for e in deletes if e.get("file_id") in id_set]
    assert len(related) == total
    assert len({str(e["file_id"]) for e in related}) == total
    assert {e["storage_key"] for e in related} == set(keys.values())


async def test_folder_purge_skips_the_quarantined_double_release(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """Quarantine already released its reservation. A folder purge that also
    holds a quarantined file must release ONLY the live rows' bytes — the
    guarded release would otherwise be asked for more than the counter holds
    and the folder's own charge would never clear."""
    owner_user = tree.owner
    owner_user.storage_used_bytes = 100  # only the live file is charged
    folder = await seed_folder(db, tree.owner.id, parent_id=tree.root.id, name="mixed")
    live = await seed_file(db, owner_user.id, folder.id, "live.bin")
    live.size_bytes = 100
    husk = await seed_file(
        db,
        owner_user.id,
        folder.id,
        "husk.bin",
        status=FileStatus.QUARANTINED,
    )
    husk.size_bytes = 999  # already released at quarantine
    folder.deleted_at = datetime.now(UTC)
    await commit(db)

    owner = headers_for(owner_user)
    assert (
        await client.delete(f"/trash/folder/{folder.id}", headers=owner)
    ).status_code == 202
    await _purge_folder(folder.id)

    assert await _used(db, owner_user.id) == 0
    assert (
        await db.execute(
            select(func.count()).select_from(File).where(File.folder_id == folder.id)
        )
    ).scalar_one() == 0


async def test_restored_targets_survive_a_stale_purge_request(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    file = await seed_file(db, tree.owner.id, tree.root.id, "keep.bin")
    file.deleted_at = datetime.now(UTC)
    folder = await seed_folder(db, tree.owner.id, parent_id=tree.root.id, name="keep")
    inner = await seed_file(db, tree.owner.id, folder.id, "inner.bin")
    folder.deleted_at = datetime.now(UTC)
    await commit(db)

    assert (await client.delete(f"/trash/file/{file.id}", headers=owner)).status_code == 202
    assert (await client.delete(f"/trash/folder/{folder.id}", headers=owner)).status_code == 202
    assert (await client.post(f"/files/{file.id}/restore", headers=owner)).status_code == 204
    assert (await client.post(f"/folders/{folder.id}/restore", headers=owner)).status_code == 204

    # Restore cancels a purge the relay has not claimed yet...
    assert await _events_for(db, "file.purge", "file_id", file.id) == []
    assert await _events_for(db, "folder.purge", "folder_id", folder.id) == []

    # ...and a delivery already in flight is a no-op (deleted_at gate).
    await _purge_file(file.id)
    await _purge_folder(folder.id)

    assert (
        await db.execute(select(File).where(File.id == file.id))
    ).scalar_one_or_none() is not None
    assert (
        await db.execute(select(File).where(File.id == inner.id))
    ).scalar_one_or_none() is not None
    assert (
        await db.execute(select(Folder).where(Folder.id == folder.id))
    ).scalar_one_or_none() is not None


async def test_retention_sweeper_enqueues_only_expired_top_level_items(
    db: AsyncSession, tree: Tree
) -> None:
    owner = tree.owner
    old = await seed_folder(db, owner.id, parent_id=tree.root.id, name="old")
    nested = await seed_folder(db, owner.id, parent_id=old.id, name="nested")
    fresh = await seed_folder(db, owner.id, parent_id=tree.root.id, name="fresh")
    old_file = await seed_file(db, owner.id, tree.root.id, "old.bin")
    nested_file = await seed_file(db, owner.id, nested.id, "nested.bin")
    # Far in the past so these are the OLDEST candidates in the shared dev DB
    # (the sweeper is global; other suites' trashed rows may coexist). The
    # assertions below are per-item, never on the global enqueued count.
    long_ago = datetime.now(UTC) - timedelta(days=4000)
    old.deleted_at = long_ago
    nested.deleted_at = long_ago
    fresh.deleted_at = datetime.now(UTC)
    old_file.deleted_at = long_ago
    nested_file.deleted_at = long_ago
    await commit(db)

    engine, factory = _factory()
    try:
        await _enqueue_expired_trash(factory)
        assert len(await _events_for(db, "folder.purge", "folder_id", old.id)) == 1
        assert len(await _events_for(db, "file.purge", "file_id", old_file.id)) == 1
        assert await _events_for(db, "folder.purge", "folder_id", nested.id) == []
        assert await _events_for(db, "folder.purge", "folder_id", fresh.id) == []
        assert await _events_for(db, "file.purge", "file_id", nested_file.id) == []

        # Unpublished dedupe: a second sweep while the relay is down adds none.
        await _enqueue_expired_trash(factory)
        assert len(await _events_for(db, "folder.purge", "folder_id", old.id)) == 1
        assert len(await _events_for(db, "file.purge", "file_id", old_file.id)) == 1
    finally:
        await engine.dispose()


async def test_login_writes_one_success_only_audit_row(
    client: AsyncClient, db: AsyncSession
) -> None:
    email = f"audit-{uuid.uuid4().hex[:10]}@example.com"
    password = "correct horse battery staple"
    registered = await client.post(
        "/auth/register", json={"email": email, "password": password}
    )
    assert registered.status_code == 201, registered.text

    failed = await client.post(
        "/auth/login", json={"email": email, "password": "wrong password"}
    )
    assert failed.status_code == 401

    ok = await client.post(
        "/auth/login", json={"email": email, "password": password}
    )
    assert ok.status_code == 200, ok.text

    rows = (
        await db.execute(
            select(AuditLog)
            .where(
                AuditLog.action == "auth.login",
                AuditLog.actor_id == uuid.UUID(registered.json()["id"]),
            )
            .order_by(AuditLog.id)
        )
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].details.get("ip")
    assert uuid.UUID(rows[0].details["family_id"])


async def test_file_and_folder_audit_trail_covers_delete_restore_purge(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    file = await seed_file(db, tree.owner.id, tree.root.id, "trail.bin")
    folder = await seed_folder(db, tree.owner.id, parent_id=tree.root.id, name="trail")
    await commit(db)

    assert (await client.post(f"/files/{file.id}/trash", headers=owner)).status_code == 204
    assert (await client.post(f"/files/{file.id}/restore", headers=owner)).status_code == 204
    assert (await client.post(f"/folders/{folder.id}/trash", headers=owner)).status_code == 204
    assert (await client.post(f"/folders/{folder.id}/restore", headers=owner)).status_code == 204

    file.deleted_at = datetime.now(UTC)
    folder.deleted_at = datetime.now(UTC)
    await commit(db)
    assert (await client.delete(f"/trash/file/{file.id}", headers=owner)).status_code == 202
    assert (await client.delete(f"/trash/folder/{folder.id}", headers=owner)).status_code == 202

    actions = (
        await db.execute(
            select(AuditLog.action)
            .where(AuditLog.actor_id == tree.owner.id)
            .order_by(AuditLog.id)
        )
    ).scalars().all()
    for expected in (
        "file.trashed",
        "file.restored",
        "folder.trashed",
        "folder.restored",
        "file.purged",
        "folder.purged",
    ):
        assert expected in actions, (expected, actions)
