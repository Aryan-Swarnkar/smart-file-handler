"""Phase 8: grant management API (owner-only, viewer|editor, by email).

Covers the parts of the sharing contract that are NOT table-driven by
test_access_matrix.py: the grant lifecycle through the real API, the
owner-only rule, duplicate/self/unknown-email handling, role changes taking
effect on the next request, keyset listing, and the audit row committed in
the same transaction.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, Permission, PermissionRole
from app.services.access_service import AccessRole, AccessService
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_grant,
    seed_user,
)
from tests.authz_matrix.test_file_target_authz import seed_file


async def _grant(
    client: AsyncClient,
    headers: dict[str, str],
    folder_id: uuid.UUID,
    email: str,
    role: str = "viewer",
) -> Response:
    return await client.post(
        f"/folders/{folder_id}/grants",
        headers=headers,
        json={"email": email, "role": role},
    )


async def test_grant_then_revoke_applies_on_next_request(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    await commit(db)
    owner_headers = headers_for(tree.owner)
    grantee_headers = headers_for(grantee)

    resp = await _grant(
        client, owner_headers, tree.target.id, grantee.email, "viewer"
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["role"] == "viewer"
    assert body["email"] == grantee.email
    assert body["grantee_id"] == str(grantee.id)

    # The grant is visible on the very next request (no cache anywhere).
    assert (
        await client.get(f"/folders/{tree.target.id}", headers=grantee_headers)
    ).status_code == 200

    # An editor/viewer can never re-share: only the owner manages grants.
    stranger = await seed_user(db)
    await commit(db)
    denied = await _grant(
        client, grantee_headers, tree.target.id, stranger.email, "viewer"
    )
    assert denied.status_code == 404
    assert denied.json()["error"]["code"] == "not_found"

    revoked = await client.delete(
        f"/folders/{tree.target.id}/grants/{grantee.id}",
        headers=owner_headers,
    )
    assert revoked.status_code == 204
    # Revocation applies on the NEXT request, exactly like the grant did.
    assert (
        await client.get(f"/folders/{tree.target.id}", headers=grantee_headers)
    ).status_code == 404

    actions = (
        (
            await db.execute(
                select(AuditLog.action)
                .where(AuditLog.actor_id == tree.owner.id)
                .order_by(AuditLog.id)
            )
        )
        .scalars()
        .all()
    )
    assert actions == ["share.granted", "share.revoked"]


async def test_unknown_email_is_404_and_writes_nothing(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    resp = await _grant(
        client,
        headers_for(tree.owner),
        tree.target.id,
        f"nobody-{uuid.uuid4().hex}@example.com",
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"
    count = (
        await db.execute(
            select(Permission).where(Permission.folder_id == tree.target.id)
        )
    ).scalars().all()
    assert count == []


async def test_self_grant_is_422(client: AsyncClient, tree: Tree) -> None:
    resp = await _grant(
        client, headers_for(tree.owner), tree.target.id, tree.owner.email
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "self_share"


async def test_duplicate_grant_is_409(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    await commit(db)
    headers = headers_for(tree.owner)
    assert (await _grant(client, headers, tree.target.id, grantee.email)).status_code == 201
    second = await _grant(client, headers, tree.target.id, grantee.email, "editor")
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "grant_exists"


async def test_stranger_cannot_grant_or_list(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    victim = await seed_user(db)
    await commit(db)
    headers = headers_for(tree.stranger)

    resp = await _grant(client, headers, tree.target.id, victim.email)
    assert resp.status_code == 404
    listed = await client.get(f"/folders/{tree.target.id}/grants", headers=headers)
    assert listed.status_code == 404


async def test_editor_cannot_grant_but_owner_can(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    editor = await seed_user(db)
    grantee = await seed_user(db)
    await seed_grant(db, editor.id, PermissionRole.EDITOR, tree.target)
    await commit(db)

    resp = await _grant(client, headers_for(editor), tree.target.id, grantee.email)
    assert resp.status_code == 404  # owner-only, never 403

    owner_resp = await _grant(
        client, headers_for(tree.owner), tree.target.id, grantee.email
    )
    assert owner_resp.status_code == 201


async def test_patch_role_changes_effective_access(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    await commit(db)
    owner_headers = headers_for(tree.owner)
    grantee_headers = headers_for(grantee)
    await _grant(client, owner_headers, tree.target.id, grantee.email, "viewer")

    # viewer cannot rename; after PATCH to editor, the same call succeeds.
    before = await client.patch(
        f"/folders/{tree.target.id}",
        headers=grantee_headers,
        json={"name": "nope"},
    )
    assert before.status_code == 404

    patched = await client.patch(
        f"/folders/{tree.target.id}/grants/{grantee.id}",
        headers=owner_headers,
        json={"role": "editor"},
    )
    assert patched.status_code == 200
    assert patched.json()["role"] == "editor"

    after = await client.patch(
        f"/folders/{tree.target.id}",
        headers=grantee_headers,
        json={"name": "renamed-by-editor"},
    )
    assert after.status_code == 200

    actions = (
        (
            await db.execute(
                select(AuditLog.action)
                .where(AuditLog.actor_id == tree.owner.id)
                .order_by(AuditLog.id)
            )
        )
        .scalars()
        .all()
    )
    assert actions == ["share.granted", "share.role_changed"]


async def test_patch_and_delete_missing_grant_are_404(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    ghost = uuid.uuid4()
    headers = headers_for(tree.owner)
    patched = await client.patch(
        f"/folders/{tree.target.id}/grants/{ghost}",
        headers=headers,
        json={"role": "editor"},
    )
    assert patched.status_code == 404
    deleted = await client.delete(
        f"/folders/{tree.target.id}/grants/{ghost}", headers=headers
    )
    assert deleted.status_code == 404


async def test_grant_listing_is_keyset_by_email(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    emails = []
    for prefix in ("a", "b", "c"):
        user = await seed_user(db)
        user.email = f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"
        await db.flush()
        emails.append(user.email)
        await seed_grant(db, user.id, PermissionRole.VIEWER, tree.target)
    await commit(db)

    headers = headers_for(tree.owner)
    first = await client.get(
        f"/folders/{tree.target.id}/grants",
        headers=headers,
        params={"limit": 2},
    )
    assert first.status_code == 200
    page1 = first.json()
    assert len(page1["items"]) == 2
    assert page1["next_cursor"] is not None

    second = await client.get(
        f"/folders/{tree.target.id}/grants",
        headers=headers,
        params={"limit": 2, "cursor": page1["next_cursor"]},
    )
    page2 = second.json()
    assert len(page2["items"]) == 1
    assert page2["next_cursor"] is None

    got = [item["email"] for item in page1["items"] + page2["items"]]
    assert got == sorted(emails)
    assert all(item["role"] == "viewer" for item in page1["items"])


async def test_folder_grant_inherits_to_descendants_and_files(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    await seed_grant(db, grantee.id, PermissionRole.VIEWER, tree.target)
    file = await seed_file(db, tree.owner.id, folder_id=tree.child.id)
    await commit(db)  # grant + file are visible to the API session
    headers = headers_for(grantee)

    assert (
        await client.get(f"/folders/{tree.target.id}", headers=headers)
    ).status_code == 200
    assert (
        await client.get(f"/folders/{tree.child.id}", headers=headers)
    ).status_code == 200
    children = await client.get(
        f"/folders/{tree.target.id}/children", headers=headers
    )
    assert str(tree.child.id) in {item["id"] for item in children.json()["items"]}
    detail = await client.get(f"/files/{file.id}", headers=headers)
    assert detail.status_code == 200


async def test_trashed_ancestor_hides_grant(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    await seed_grant(db, grantee.id, PermissionRole.EDITOR, tree.target)
    tree.parent.deleted_at = datetime.now(UTC)
    await commit(db)

    headers = headers_for(grantee)
    assert (
        await client.get(f"/folders/{tree.target.id}", headers=headers)
    ).status_code == 404
    # the owner keeps access (trash is theirs) — sanity for the asymmetry
    assert (
        await client.get(
            f"/folders/{tree.target.id}", headers=headers_for(tree.owner)
        )
    ).status_code == 200


async def test_concurrent_duplicate_grants_one_wins(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """Two identical POSTs race past the existence probe: the unique
    constraint is the referee, the loser must get 409 (never 500), and
    exactly one grant + one audit row must exist."""
    grantee = await seed_user(db)
    await commit(db)
    headers = headers_for(tree.owner)

    async def attempt() -> Response:
        return await _grant(client, headers, tree.target.id, grantee.email)

    first, second = await asyncio.gather(attempt(), attempt())
    assert sorted([first.status_code, second.status_code]) == [201, 409]

    grants = (
        await db.execute(
            select(Permission).where(Permission.folder_id == tree.target.id)
        )
    ).scalars().all()
    assert len(grants) == 1

    audits = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.actor_id == tree.owner.id,
                AuditLog.action == "share.granted",
            )
        )
    ).scalars().all()
    assert len(audits) == 1


async def test_file_grant_via_api(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, folder_id=tree.target.id)
    await commit(db)
    owner_headers = headers_for(tree.owner)
    grantee_headers = headers_for(grantee)

    created = await client.post(
        f"/files/{file.id}/grants",
        headers=owner_headers,
        json={"email": grantee.email, "role": "editor"},
    )
    assert created.status_code == 201
    assert created.json()["role"] == "editor"

    # Direct file grant makes the file readable even though no folder grant
    # exists anywhere on its chain.
    detail = await client.get(f"/files/{file.id}", headers=grantee_headers)
    assert detail.status_code == 200

    listed = await client.get(f"/files/{file.id}/grants", headers=owner_headers)
    assert [item["email"] for item in listed.json()["items"]] == [grantee.email]

    revoked = await client.delete(
        f"/files/{file.id}/grants/{grantee.id}", headers=owner_headers
    )
    assert revoked.status_code == 204
    assert (
        await client.get(f"/files/{file.id}", headers=grantee_headers)
    ).status_code == 404

    # AccessService agrees with the API at the DB level (belt and braces).
    role = await AccessService(db).resolve_role(tree.owner.id, file)
    assert role is AccessRole.OWNER
