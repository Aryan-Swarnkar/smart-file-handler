"""Phase 8: GET /shared-with-me semantics.

Locked with the user: the listing contains items with a DIRECT grant only —
a folder grant is one row (the shared root), and everything inherited under
it appears when that root is browsed, never as extra top-level rows. Trashed
chains and quarantined files are excluded, direction of both sorts is fixed,
and cursors carry their sort (Phase 4 precedent).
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
    seed_grant,
    seed_user,
)
from tests.authz_matrix.test_file_target_authz import seed_file


async def _setup(db: AsyncSession, tree: Tree) -> tuple[object, object]:
    """grantee gets: a folder grant on `target`, a direct file grant on a
    file in root, and (unlisted) inherited access to `child` + a file in it."""
    grantee = await seed_user(db)
    tree.target.name = "aaa-shared-folder"
    root_file = await seed_file(
        db, tree.owner.id, folder_id=tree.root.id, name="zzz-shared-file.bin"
    )
    inherited_file = await seed_file(
        db, tree.owner.id, folder_id=tree.child.id, name="inherited.bin"
    )
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, tree.target)
    await seed_grant(db, grantee.id, PermissionRole.EDITOR, root_file)
    await commit(db)
    return grantee, (root_file, inherited_file)


async def test_lists_direct_grants_only(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee, (root_file, inherited_file) = await _setup(db, tree)
    resp = await client.get("/shared-with-me", headers=headers_for(grantee))
    assert resp.status_code == 200
    body = resp.json()
    names = [item["name"] for item in body["items"]]
    # name ASC: "aaa-shared-folder" then "zzz-shared-file.bin"
    assert names == ["aaa-shared-folder", "zzz-shared-file.bin"]

    folder_item, file_item = body["items"]
    assert folder_item["type"] == "folder"
    assert folder_item["id"] == str(tree.target.id)
    assert folder_item["role"] == "viewer"
    assert folder_item["owner_email"] == tree.owner.email
    assert file_item["type"] == "file"
    assert file_item["id"] == str(root_file.id)
    assert file_item["role"] == "editor"

    ids = {item["id"] for item in body["items"]}
    assert str(tree.child.id) not in ids  # inherited, not a shared root
    assert str(inherited_file.id) not in ids


async def test_keyset_walks_both_sorts_exactly_once(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee, _ = await _setup(db, tree)
    headers = headers_for(grantee)

    for sort in ("name", "created_at"):
        seen: list[str] = []
        cursor = None
        for _ in range(5):  # hard stop: the walk must finish on its own
            params: dict[str, str | int] = {"sort": sort, "limit": 1}
            if cursor:
                params["cursor"] = cursor
            resp = await client.get("/shared-with-me", headers=headers, params=params)
            assert resp.status_code == 200
            page = resp.json()
            seen.extend(item["id"] for item in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert len(seen) == 2, f"{sort}: visited {len(seen)} rows"
        assert len(set(seen)) == 2, f"{sort}: duplicate rows across pages"

        full = (
            await client.get("/shared-with-me", headers=headers, params={"sort": sort})
        ).json()
        assert seen == [item["id"] for item in full["items"]]


async def test_created_at_sort_is_newest_first(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee, (root_file, _) = await _setup(db, tree)
    body = (
        await client.get(
            "/shared-with-me",
            headers=headers_for(grantee),
            params={"sort": "created_at"},
        )
    ).json()
    # the file was created after the (long-existing) target folder
    assert body["items"][0]["id"] == str(root_file.id)


async def test_trashed_ancestor_removes_the_shared_root(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee, _ = await _setup(db, tree)
    tree.parent.deleted_at = datetime.now(UTC)
    await commit(db)

    body = (
        await client.get("/shared-with-me", headers=headers_for(grantee))
    ).json()
    types = {item["type"] for item in body["items"]}
    ids = {item["id"] for item in body["items"]}
    assert str(tree.target.id) not in ids  # its chain is trashed
    assert types == {"file"}  # the root-level file grant survives


async def test_quarantined_file_grant_is_hidden(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee, (root_file, _) = await _setup(db, tree)
    root_file.status = FileStatus.QUARANTINED
    await commit(db)

    body = (
        await client.get("/shared-with-me", headers=headers_for(grantee))
    ).json()
    assert str(root_file.id) not in {item["id"] for item in body["items"]}


async def test_revoke_removes_the_row_on_next_request(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee, _ = await _setup(db, tree)
    headers = headers_for(grantee)
    before = (await client.get("/shared-with-me", headers=headers)).json()
    assert len(before["items"]) == 2

    revoked = await client.delete(
        f"/folders/{tree.target.id}/grants/{grantee.id}",
        headers=headers_for(tree.owner),
    )
    assert revoked.status_code == 204
    after = (await client.get("/shared-with-me", headers=headers)).json()
    assert [item["type"] for item in after["items"]] == ["file"]


async def test_empty_for_a_user_with_no_grants(
    client: AsyncClient, tree: Tree
) -> None:
    body = (
        await client.get("/shared-with-me", headers=headers_for(tree.stranger))
    ).json()
    assert body == {"items": [], "next_cursor": None}


async def test_bad_and_mismatched_cursors_are_422(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee, _ = await _setup(db, tree)
    headers = headers_for(grantee)
    page = (
        await client.get(
            "/shared-with-me", headers=headers, params={"sort": "name", "limit": 1}
        )
    ).json()
    name_cursor = page["next_cursor"]
    assert name_cursor

    mismatched = await client.get(
        "/shared-with-me",
        headers=headers,
        params={"sort": "created_at", "cursor": name_cursor},
    )
    assert mismatched.status_code == 422
    assert mismatched.json()["error"]["code"] == "bad_cursor"

    tampered = await client.get(
        "/shared-with-me",
        headers=headers,
        params={"sort": "name", "cursor": "not-a-real-cursor"},
    )
    assert tampered.status_code == 422
    assert tampered.json()["error"]["code"] == "bad_cursor"

    bad_sort = await client.get(
        "/shared-with-me", headers=headers, params={"sort": "size"}
    )
    assert bad_sort.status_code == 422
    assert bad_sort.json()["error"]["code"] == "bad_filter"
