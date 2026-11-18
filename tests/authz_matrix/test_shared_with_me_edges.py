"""Phase 8.5: GET /shared-with-me edge coverage.

Locks the decisions the Phase 8 suite left implicit: a grant whose target sits
under a trashed ancestor (or is itself trashed) disappears, nested direct
grants are all listed, the (name, item_type, item_id) tie-break makes walks
deterministic with duplicate names, cursor values survive "|", a mid-walk
insert never duplicates a row, a foreign cursor leaks nothing, and the
Phase 8.5 status rule applies to the anonymous surface ONLY (a pending upload
granted to a user still shows up here).
"""

from __future__ import annotations

from datetime import UTC, datetime

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FileStatus, PermissionRole
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_folder,
    seed_grant,
    seed_user,
)
from tests.authz_matrix.sharing_helpers import seed_file, walk


async def test_file_grant_under_trashed_folder_is_hidden(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, tree.child.id, "deep.bin")
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, file)
    tree.target.deleted_at = datetime.now(UTC)  # ancestor of tree.child
    await commit(db)

    body = (
        await client.get("/shared-with-me", headers=headers_for(grantee))
    ).json()
    assert body["items"] == []


async def test_self_trashed_folder_grant_is_hidden(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, tree.target)
    tree.target.deleted_at = datetime.now(UTC)
    await commit(db)

    body = (
        await client.get("/shared-with-me", headers=headers_for(grantee))
    ).json()
    assert body["items"] == []


async def test_nested_direct_grants_are_all_listed(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, tree.child.id, "nested.bin")
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, tree.target)
    await seed_grant(db, grantee.id, PermissionRole.EDITOR, tree.child)
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, file)
    await commit(db)

    body = (
        await client.get("/shared-with-me", headers=headers_for(grantee))
    ).json()
    assert [item["name"] for item in body["items"]] == [
        tree.child.name,
        "nested.bin",
        tree.target.name,
    ]
    assert {item["id"] for item in body["items"]} == {
        str(tree.target.id),
        str(tree.child.id),
        str(file.id),
    }
    roles = {item["id"]: item["role"] for item in body["items"]}
    assert roles[str(tree.child.id)] == "editor"
    assert roles[str(file.id)] == "viewer"


async def test_same_name_file_and_folder_tie_break_walk(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, tree.root.id, "same")
    folder = await seed_folder(
        db, tree.owner.id, parent_id=tree.root.id, name="same"
    )
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, file)
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, folder)
    await commit(db)

    walked = await walk(
        client, "/shared-with-me", headers=headers_for(grantee), params={"limit": 1}
    )
    # item_type ASC: "file" < "folder" is the documented tie-break.
    assert walked == [str(file.id), str(folder.id)]


async def test_pipe_in_name_survives_the_cursor(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    piped = await seed_file(db, tree.owner.id, tree.root.id, "a|b|weird.bin")
    plain = await seed_file(db, tree.owner.id, tree.root.id, "z.bin")
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, piped)
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, plain)
    await commit(db)

    names = await walk(
        client,
        "/shared-with-me",
        headers=headers_for(grantee),
        params={"limit": 1},
        key="name",
    )
    assert names == ["a|b|weird.bin", "z.bin"]


async def test_mid_walk_insert_never_duplicates(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    headers = headers_for(grantee)
    made = {}
    for name in ("a1", "b1", "c1"):
        file = await seed_file(db, tree.owner.id, tree.root.id, name)
        await seed_grant(db, grantee.id, PermissionRole.VIEWER, file)
        made[name] = file
    await commit(db)

    seen: list[str] = []
    page = (
        await client.get(
            "/shared-with-me", headers=headers, params={"sort": "name", "limit": 1}
        )
    ).json()
    assert [item["name"] for item in page["items"]] == ["a1"]
    seen.append(page["items"][0]["id"])
    cursor = page["next_cursor"]
    assert cursor

    inserted = await seed_file(db, tree.owner.id, tree.root.id, "a15")
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, inserted)
    await commit(db)

    while cursor is not None:
        page = (
            await client.get(
                "/shared-with-me",
                headers=headers,
                params={"sort": "name", "limit": 1, "cursor": cursor},
            )
        ).json()
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]

    assert seen == [
        str(made["a1"].id),
        str(inserted.id),
        str(made["b1"].id),
        str(made["c1"].id),
    ]
    assert len(set(seen)) == 4


async def test_foreign_cursor_leaks_nothing(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    alice = await seed_user(db)
    bob = await seed_user(db)
    carol = await seed_user(db)
    for name in ("a.bin", "b.bin"):
        file = await seed_file(db, tree.owner.id, tree.root.id, name)
        await seed_grant(db, alice.id, PermissionRole.VIEWER, file)
    bob_file = await seed_file(db, tree.owner.id, tree.root.id, "z.bin")
    await seed_grant(db, bob.id, PermissionRole.VIEWER, bob_file)
    await commit(db)

    alice_page = (
        await client.get(
            "/shared-with-me",
            headers=headers_for(alice),
            params={"sort": "name", "limit": 1},
        )
    ).json()
    alice_cursor = alice_page["next_cursor"]
    assert alice_cursor

    bob_body = (
        await client.get(
            "/shared-with-me",
            headers=headers_for(bob),
            params={"sort": "name", "limit": 10, "cursor": alice_cursor},
        )
    ).json()
    assert [item["id"] for item in bob_body["items"]] == [str(bob_file.id)]

    carol_body = (
        await client.get(
            "/shared-with-me",
            headers=headers_for(carol),
            params={"sort": "name", "cursor": alice_cursor},
        )
    ).json()
    assert carol_body["items"] == []


async def test_pending_upload_grant_still_listed_for_the_grantee(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """Phase 8.5 status rule is anonymous-only: an authenticated grantee keeps
    the Phase 8 behavior (they can poll the upload)."""
    grantee = await seed_user(db)
    file = await seed_file(
        db,
        tree.owner.id,
        tree.root.id,
        "half-uploaded.bin",
        status=FileStatus.PENDING_UPLOAD,
    )
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, file)
    await commit(db)

    body = (
        await client.get("/shared-with-me", headers=headers_for(grantee))
    ).json()
    assert [item["id"] for item in body["items"]] == [str(file.id)]


async def test_listing_limit_bounds_are_422(
    client: AsyncClient, tree: Tree
) -> None:
    headers = headers_for(tree.stranger)
    for bad in ({"limit": 0}, {"limit": 101}):
        assert (
            await client.get("/shared-with-me", headers=headers, params=bad)
        ).status_code == 422
