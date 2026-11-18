"""Phase 10 label browse: GET /labels and GET /labels/{id}/files.

Labels are per-user rows, so another account's id must be indistinguishable
from a ghost id (404). Counts and listings cover the LIVE drive only: a
trashed file and a file inside a trashed folder both disappear.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FileLabel, Label, LabelKind
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_folder,
)
from tests.authz_matrix.sharing_helpers import seed_file, walk


async def _label(
    db: AsyncSession,
    owner_id: uuid.UUID,
    name: str,
    kind: LabelKind = LabelKind.THING,
) -> Label:
    label = Label(user_id=owner_id, name=name, kind=kind)
    db.add(label)
    await db.flush()
    return label


async def _attach(
    db: AsyncSession, file_id: uuid.UUID, label_id: uuid.UUID
) -> None:
    db.add(FileLabel(file_id=file_id, label_id=label_id, confidence=0.9))
    await db.flush()


async def test_labels_listing_counts_live_files_and_pages_by_name(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = tree.owner
    alpha = await _label(db, owner.id, "alpha")
    await _label(db, owner.id, "beta", LabelKind.DOC_TOPIC)
    gamma = await _label(db, owner.id, "gamma")
    foreign = await _label(db, tree.stranger.id, "alpha")

    live1 = await seed_file(db, owner.id, tree.root.id, "a1.png")
    live2 = await seed_file(db, owner.id, tree.target.id, "a2.png")
    trashed = await seed_file(db, owner.id, tree.root.id, "a3.png")
    trashed.deleted_at = datetime.now(UTC)
    in_trashed_folder = await seed_file(db, owner.id, tree.sibling.id, "g1.png")
    tree.sibling.deleted_at = datetime.now(UTC)
    await commit(db)

    for file in (live1, live2, trashed):
        await _attach(db, file.id, alpha.id)
    await _attach(db, in_trashed_folder.id, gamma.id)
    await _attach(db, live1.id, foreign.id)
    await commit(db)

    headers = headers_for(owner)
    first = await client.get("/labels", headers=headers, params={"limit": 1})
    assert first.status_code == 200, first.text
    assert first.json()["items"] == [
        {"id": str(alpha.id), "name": "alpha", "kind": "thing", "file_count": 2}
    ]
    assert first.json()["next_cursor"]

    names = await walk(client, "/labels", headers=headers, params={"limit": 1}, key="name")
    assert names == ["alpha", "beta", "gamma"]

    all_items = (
        await client.get("/labels", headers=headers, params={"limit": 100})
    ).json()["items"]
    assert [(i["name"], i["file_count"]) for i in all_items] == [
        ("alpha", 2),
        ("beta", 0),
        ("gamma", 0),
    ]

    assert (await client.get("/labels")).status_code == 401
    bad = await client.get("/labels", headers=headers, params={"cursor": "nope"})
    assert bad.status_code == 422, bad.text
    assert bad.json()["error"]["code"] == "bad_cursor"


async def test_label_files_are_newest_first_and_exclude_trash(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = tree.owner
    label = await _label(db, owner.id, "report", LabelKind.DOC_TOPIC)
    trashed_folder = await seed_folder(
        db, owner.id, parent_id=tree.root.id, name="archived"
    )
    trashed_folder.deleted_at = datetime.now(UTC)

    files = []
    for index in range(4):
        file = await seed_file(db, owner.id, tree.root.id, f"r{index}.pdf")
        file.created_at = datetime.now(UTC) - timedelta(minutes=index)
        files.append(file)
    trashed_file = await seed_file(db, owner.id, tree.root.id, "gone.pdf")
    trashed_file.deleted_at = datetime.now(UTC)
    hidden_by_folder = await seed_file(db, owner.id, trashed_folder.id, "old.pdf")
    await commit(db)

    for file in files:
        await _attach(db, file.id, label.id)
    await _attach(db, trashed_file.id, label.id)
    await _attach(db, hidden_by_folder.id, label.id)

    foreign = await _label(db, tree.stranger.id, "report", LabelKind.DOC_TOPIC)
    await commit(db)

    headers = headers_for(owner)
    page = await walk(client, f"/labels/{label.id}/files", headers=headers, params={"limit": 1})
    assert page == [str(f.id) for f in files]  # newest → oldest

    body = await client.get(f"/labels/{label.id}/files", headers=headers)
    assert body.status_code == 200, body.text
    item = body.json()["items"][0]
    assert item["id"] == str(files[0].id)
    for field in ("original_name", "mime_type", "size_bytes", "status", "created_at"):
        assert field in item
    assert len(body.json()["items"]) == 4

    assert (
        await client.get(f"/labels/{foreign.id}/files", headers=headers)
    ).status_code == 404
    assert (
        await client.get(f"/labels/{uuid.uuid4()}/files", headers=headers)
    ).status_code == 404

    bad = await client.get(
        f"/labels/{label.id}/files", headers=headers, params={"cursor": "nope"}
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["error"]["code"] == "bad_cursor"


async def test_label_browse_is_empty_for_a_stranger(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    label = await _label(db, tree.owner.id, "private")
    file = await seed_file(db, tree.owner.id, tree.root.id, "private.png")
    await _attach(db, file.id, label.id)
    await commit(db)

    stranger = headers_for(tree.stranger)
    listed = await client.get("/labels", headers=stranger)
    assert listed.status_code == 200
    assert listed.json()["items"] == []
    assert (
        await client.get(f"/labels/{label.id}/files", headers=stranger)
    ).status_code == 404
