"""Phase 8.5: grant-management edge coverage.

Phase 8 exercised the folder grant lifecycle. These tests close the file-grant
PATCH path (never called before), role validation, email casing, the audit
payload shape, audit/state atomicity under a forced failure, listing bounds,
and per-email rate-limit isolation.
"""

from __future__ import annotations

import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.models import AuditLog, Permission
from app.services.access_service import AccessRole, AccessService
from app.services.audit_service import AuditService
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_user,
)
from tests.authz_matrix.sharing_helpers import seed_file


async def test_file_grant_patch_role_and_same_role_is_silent(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, tree.target.id, "shared.bin")
    await commit(db)
    owner = headers_for(tree.owner)
    grantee_headers = headers_for(grantee)

    created = await client.post(
        f"/files/{file.id}/grants",
        headers=owner,
        json={"email": grantee.email, "role": "viewer"},
    )
    assert created.status_code == 201
    assert (
        await client.get(f"/files/{file.id}", headers=grantee_headers)
    ).status_code == 200
    assert (
        await AccessService(db).resolve_role(grantee.id, file)
    ) is AccessRole.VIEWER

    patched = await client.patch(
        f"/files/{file.id}/grants/{grantee.id}",
        headers=owner,
        json={"role": "editor"},
    )
    assert patched.status_code == 200
    assert patched.json()["role"] == "editor"
    assert patched.json()["email"] == grantee.email

    # The new role is what the next authorization decision sees (no cache).
    assert (
        await AccessService(db).resolve_role(grantee.id, file)
    ) is AccessRole.EDITOR
    assert (
        await client.get(f"/files/{file.id}", headers=grantee_headers)
    ).status_code == 200

    # Idempotent PATCH: same role, 200, and NO extra audit row.
    same = await client.patch(
        f"/files/{file.id}/grants/{grantee.id}",
        headers=owner,
        json={"role": "editor"},
    )
    assert same.status_code == 200
    assert same.json()["permission_id"] == patched.json()["permission_id"]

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


async def test_invalid_role_is_422_on_create_and_patch(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, tree.target.id, "roles.bin")
    await commit(db)
    owner = headers_for(tree.owner)

    bad_create = await client.post(
        f"/files/{file.id}/grants",
        headers=owner,
        json={"email": grantee.email, "role": "owner"},
    )
    assert bad_create.status_code == 422

    created = await client.post(
        f"/files/{file.id}/grants",
        headers=owner,
        json={"email": grantee.email, "role": "viewer"},
    )
    assert created.status_code == 201
    bad_patch = await client.patch(
        f"/files/{file.id}/grants/{grantee.id}",
        headers=owner,
        json={"role": "admin"},
    )
    assert bad_patch.status_code == 422


async def test_email_matching_is_case_insensitive_and_self_variant_is_422(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, tree.target.id, "case.bin")
    await commit(db)
    owner = headers_for(tree.owner)

    created = await client.post(
        f"/files/{file.id}/grants",
        headers=owner,
        json={"email": grantee.email.upper(), "role": "viewer"},
    )
    assert created.status_code == 201
    # The response echoes the STORED address, not the caller's casing.
    assert created.json()["email"] == grantee.email
    assert created.json()["grantee_id"] == str(grantee.id)

    self_variant = await client.post(
        f"/files/{file.id}/grants",
        headers=owner,
        json={"email": tree.owner.email.upper(), "role": "viewer"},
    )
    assert self_variant.status_code == 422
    assert self_variant.json()["error"]["code"] == "self_share"


async def test_grant_audit_details_shape(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, tree.target.id, "audited.bin")
    await commit(db)
    owner = headers_for(tree.owner)

    assert (
        await client.post(
            f"/files/{file.id}/grants",
            headers=owner,
            json={"email": grantee.email, "role": "viewer"},
        )
    ).status_code == 201
    assert (
        await client.patch(
            f"/files/{file.id}/grants/{grantee.id}",
            headers=owner,
            json={"role": "editor"},
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/files/{file.id}/grants/{grantee.id}", headers=owner
        )
    ).status_code == 204

    rows = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.actor_id == tree.owner.id)
            .order_by(AuditLog.id)
        )
    ).scalars().all()
    assert [row.action for row in rows] == [
        "share.granted",
        "share.role_changed",
        "share.revoked",
    ]
    target = {"target_type": "file", "target_id": str(file.id)}
    assert rows[0].details == {
        **target,
        "grantee_id": str(grantee.id),
        "grantee_email": grantee.email,
        "role": "viewer",
    }
    assert rows[1].details == {
        **target,
        "grantee_id": str(grantee.id),
        "grantee_email": grantee.email,
        "role": "editor",
    }
    assert rows[2].details == {**target, "grantee_id": str(grantee.id)}
    for row in rows:
        blob = str(row.details)
        for forbidden in ("token", "hash", "storage_key", "password"):
            assert forbidden not in blob


async def test_audit_failure_rolls_back_the_grant(
    client: AsyncClient, db: AsyncSession, tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit row and the grant share one transaction: if the audit write
    fails, the grant must not exist afterwards."""
    grantee = await seed_user(db)
    file = await seed_file(db, tree.owner.id, tree.target.id, "rollback.bin")
    await commit(db)

    async def boom(*args: object, **kwargs: object) -> None:
        await asyncio.sleep(0)
        raise RuntimeError("audit writer exploded")

    monkeypatch.setattr(AuditService, "record", boom)

    with pytest.raises(RuntimeError, match="audit writer exploded"):
        await client.post(
            f"/files/{file.id}/grants",
            headers=headers_for(tree.owner),
            json={"email": grantee.email, "role": "viewer"},
        )

    grants = (
        await db.execute(select(Permission).where(Permission.file_id == file.id))
    ).scalars().all()
    assert grants == []
    audits = (
        await db.execute(
            select(AuditLog).where(AuditLog.actor_id == tree.owner.id)
        )
    ).scalars().all()
    assert audits == []


async def test_grant_listing_limits_and_malformed_cursor(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    headers = headers_for(tree.owner)
    url = f"/folders/{tree.target.id}/grants"

    for bad in ({"limit": 0}, {"limit": 101}):
        assert (await client.get(url, headers=headers, params=bad)).status_code == 422

    malformed = await client.get(url, headers=headers, params={"cursor": "garbage"})
    assert malformed.status_code == 422
    assert malformed.json()["error"]["code"] == "bad_cursor"


async def test_share_email_rate_limit_is_per_email(
    client: AsyncClient,
    db: AsyncSession,
    tree: Tree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await seed_user(db)
    second = await seed_user(db)
    await commit(db)
    headers = headers_for(tree.owner)
    url = f"/folders/{tree.target.id}/grants"

    monkeypatch.setenv("SHARE_EMAIL_RATELIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()

    assert (
        await client.post(
            url, headers=headers, json={"email": first.email, "role": "viewer"}
        )
    ).status_code == 201
    assert (
        await client.post(
            url, headers=headers, json={"email": first.email, "role": "viewer"}
        )
    ).status_code == 409
    limited = await client.post(
        url, headers=headers, json={"email": first.email, "role": "viewer"}
    )
    assert limited.status_code == 429

    # A different address has its own bucket: no collateral 429.
    other = await client.post(
        url, headers=headers, json={"email": second.email, "role": "viewer"}
    )
    assert other.status_code == 201
