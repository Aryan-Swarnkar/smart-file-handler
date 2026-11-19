"""Phase 10 battle-test: purge resilience and poison-message handling.

The happy path and the crash-resume path live in
`tests/authz_matrix/test_purge.py`. This file only exercises the paths that a
redelivery, a stale delivery or a malformed payload can reach, where the
required outcome is a *no-op* (never a deletion of live data) and the queue
must not spin forever:

- a purge delivery for a live, missing or never-trashed target deletes nothing;
- an empty trashed folder loses only its row;
- duplicate deliveries release quota exactly once;
- the relay maps both purge events and dead-letters malformed payloads;
- `delete_object` retries transient S3 errors and gives up loudly;
- poison ids/keys never raise out of the task body.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from celery.exceptions import Retry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import File, Folder, Outbox, User
from app.workers import relay as relay_module
from app.workers import tasks as tasks_module
from app.workers.tasks import _purge_file, _purge_folder
from tests.failure_injection.conftest import (
    FakeBroker,
    FakeTask,
    make_factory,
    seed_file,
    seed_outbox_event,
    seed_user_with_quota,
)


def _run_in_thread(fn: Callable[..., Any], *args: Any) -> None:
    """Run a Celery task body the way the worker does (own thread + loop).

    `delete_object` calls asyncio.run, which cannot run inside pytest's loop.
    Failures are re-raised on the test thread.
    """
    caught: list[BaseException] = []

    def target() -> None:
        try:
            fn(*args)
        except BaseException as exc:
            caught.append(exc)

    thread = threading.Thread(target=target)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive(), "task body hung"
    if caught:
        raise caught[0]


def _invoke(task: Any, fake_self: Any, *args: Any) -> None:
    """Call a `bind=True` task body with an explicit fake `self`.

    The task object is a Celery Proxy whose `.run` is bound to the real Task
    instance, so `.__func__` is the only way to inject a FakeTask (retry
    counters without a broker).
    """
    _run_in_thread(task.run.__func__, fake_self, *args)


async def _deleted_events(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        (await db.execute(select(Outbox.payload).where(Outbox.event_type == "storage.delete")))
        .scalars()
        .all()
    )
    return [dict(row) for row in rows]


async def _used(db: AsyncSession, user_id: uuid.UUID) -> int:
    return (
        await db.execute(select(User.storage_used_bytes).where(User.id == user_id))
    ).scalar_one()


async def _folder(
    db: AsyncSession,
    owner_id: uuid.UUID,
    name: str,
    *,
    parent_id: uuid.UUID | None = None,
    deleted_at: datetime | None = None,
) -> Folder:
    folder = Folder(owner_id=owner_id, name=name, parent_id=parent_id, deleted_at=deleted_at)
    db.add(folder)
    await db.flush()
    return folder


# --- no-op deliveries ------------------------------------------------------------


async def test_purge_file_delivery_for_a_live_row_deletes_nothing(
    db: AsyncSession,
) -> None:
    """A redelivered purge whose target was restored after the relay claimed
    the event must not destroy the now-live file or its object."""
    user = await seed_user_with_quota(db)
    file = await seed_file(db, user, size_bytes=100, kind=None, plant_object=True)
    user.storage_used_bytes = 100
    await db.commit()

    await _purge_file(file.id)

    assert (await db.execute(select(File).where(File.id == file.id))).scalar_one_or_none()
    assert await _used(db, user.id) == 100
    assert await _deleted_events(db) == []


async def test_purge_file_delivery_for_a_missing_row_is_a_noop(
    db: AsyncSession,
) -> None:
    user = await seed_user_with_quota(db)
    user.storage_used_bytes = 100
    await db.commit()

    await _purge_file(uuid.uuid4())  # never existed / already purged

    assert await _used(db, user.id) == 100
    assert await _deleted_events(db) == []


async def test_purge_folder_delivery_for_a_live_root_deletes_nothing(
    db: AsyncSession,
) -> None:
    user = await seed_user_with_quota(db)
    root = await _folder(db, user.id, "root")
    live = await _folder(db, user.id, "live", parent_id=root.id)
    file = await seed_file(db, user, size_bytes=100, kind=None)
    file.folder_id = live.id
    user.storage_used_bytes = 100
    await db.commit()

    await _purge_folder(live.id)

    assert (await db.execute(select(Folder).where(Folder.id == live.id))).scalar_one_or_none()
    assert (await db.execute(select(File).where(File.id == file.id))).scalar_one_or_none()
    assert await _used(db, user.id) == 100
    assert await _deleted_events(db) == []


async def test_purge_folder_delivery_for_a_missing_root_is_a_noop(
    db: AsyncSession,
) -> None:
    user = await seed_user_with_quota(db)
    user.storage_used_bytes = 100
    await db.commit()

    await _purge_folder(uuid.uuid4())

    assert await _used(db, user.id) == 100
    assert await _deleted_events(db) == []


async def test_purge_of_an_empty_trashed_folder_removes_only_the_row(
    db: AsyncSession,
) -> None:
    """No files means no quota movement and no storage.delete at all — the
    batch loop falls straight through to the folder row."""
    user = await seed_user_with_quota(db)
    root = await _folder(db, user.id, "root")
    trashed = await _folder(db, user.id, "empty", parent_id=root.id, deleted_at=datetime.now(UTC))
    child = await _folder(db, user.id, "child", parent_id=trashed.id, deleted_at=datetime.now(UTC))
    await db.commit()

    await _purge_folder(trashed.id)

    assert (
        await db.execute(select(Folder).where(Folder.id == trashed.id))
    ).scalar_one_or_none() is None
    # ON DELETE CASCADE takes the (also trashed) descendant folder.
    assert (
        await db.execute(select(Folder).where(Folder.id == child.id))
    ).scalar_one_or_none() is None
    assert await _deleted_events(db) == []
    assert await _used(db, user.id) == 0


async def test_duplicate_purge_deliveries_release_quota_exactly_once(
    db: AsyncSession,
) -> None:
    user = await seed_user_with_quota(db)
    file = await seed_file(db, user, size_bytes=100, kind=None)
    file.deleted_at = datetime.now(UTC)
    user.storage_used_bytes = 100
    await db.commit()

    await _purge_file(file.id)
    await _purge_file(file.id)  # redelivery of the same message

    assert await _used(db, user.id) == 0
    events = await _deleted_events(db)
    assert len(events) == 1
    assert events[0]["file_id"] == str(file.id)


# --- relay mapping ---------------------------------------------------------------


async def test_relay_maps_purge_events_and_dead_letters_malformed_payloads(
    db: AsyncSession,
) -> None:
    folder_id, file_id = uuid.uuid4(), uuid.uuid4()
    good_folder = await seed_outbox_event(
        db, event_type="folder.purge", payload={"folder_id": str(folder_id)}
    )
    good_file = await seed_outbox_event(
        db, event_type="file.purge", payload={"file_id": str(file_id)}
    )
    wrong_key = await seed_outbox_event(
        db, event_type="folder.purge", payload={"file_id": str(file_id)}
    )
    wrong_type = await seed_outbox_event(db, event_type="file.purge", payload={"file_id": 42})
    await db.commit()

    broker = FakeBroker()
    engine, _ = make_factory()
    try:
        published = await relay_module._cycle(engine, broker)
    finally:
        await engine.dispose()

    assert published == 4  # all four stamped, malformed ones dead-lettered
    assert ("purge_folder", {"folder_id": str(folder_id)}) in broker.sent_kwargs
    assert ("purge_file", {"file_id": str(file_id)}) in broker.sent_kwargs
    assert len(broker.sent_kwargs) == 2
    assert all(name != "process_file" for name, _ in broker.sent_kwargs)
    for row in (wrong_key, wrong_type):
        stamped = (
            await db.execute(select(Outbox.published_at).where(Outbox.id == row.id))
        ).scalar_one()
        assert stamped is not None
    for row in (good_folder, good_file):
        stamped = (
            await db.execute(select(Outbox.published_at).where(Outbox.id == row.id))
        ).scalar_one()
        assert stamped is not None


# --- delete_object ----------------------------------------------------------------


async def test_delete_object_retries_transient_storage_errors(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(storage_key: str) -> None:
        raise RuntimeError("s3 is down")

    monkeypatch.setattr(tasks_module, "_delete_object", boom)
    task = FakeTask(retries=0)

    with pytest.raises(Retry):
        _invoke(tasks_module.delete_object, task, "owner/key.bin")

    assert len(task.retry_calls) == 1
    assert task.retry_calls[0] > 0


async def test_delete_object_gives_up_after_max_retries_without_raising(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(storage_key: str) -> None:
        raise RuntimeError("s3 is still down")

    monkeypatch.setattr(tasks_module, "_delete_object", boom)
    task = FakeTask(retries=5, max_retries=5)

    _invoke(tasks_module.delete_object, task, "owner/key.bin")

    assert task.retry_calls == []  # CRITICAL logged instead of an endless retry


@pytest.mark.parametrize("bad_key", ["", None, 123])
async def test_delete_object_ignores_poison_storage_keys(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, bad_key: Any
) -> None:
    async def must_not_run(storage_key: str) -> None:
        raise AssertionError("storage must not be touched for a poison key")

    monkeypatch.setattr(tasks_module, "_delete_object", must_not_run)
    task = FakeTask()

    _invoke(tasks_module.delete_object, task, bad_key)

    assert task.retry_calls == []


@pytest.mark.parametrize(
    ("body", "raw_id"),
    [
        (tasks_module.purge_file, "not-a-uuid"),
        (tasks_module.purge_file, ""),
        (tasks_module.purge_folder, "not-a-uuid"),
    ],
)
async def test_purge_task_bodies_ignore_poison_ids(
    db: AsyncSession, body: Any, raw_id: str
) -> None:
    task = FakeTask()

    _invoke(body, task, raw_id)

    assert task.retry_calls == []
    assert await _deleted_events(db) == []
