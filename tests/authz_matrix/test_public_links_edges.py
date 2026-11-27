"""Phase 8.5: public-link edge coverage.

The Phase 8 suite proves the contract on live targets. This suite attacks the
paths it never reached: the hardening headers on ERROR responses, the
anonymous visibility boundary (quarantined / pending_upload / failed), trashed
and deleted children, subtree motion, descendant download rules, keyset
pagination of both new listings, unknown-id revoke, concurrent revokes,
per-token rate-limit isolation, and the "no secret ever reaches audit/logs"
invariant.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.models import AuditLog, FileKind, FileStatus, ShareLink
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_folder,
)
from tests.authz_matrix.sharing_helpers import (
    assert_hardened,
    create_link,
    link_token,
    seed_file,
    walk,
)

MISSING_TARGET = uuid.uuid4()


async def test_hardening_headers_on_every_error_shape(
    client: AsyncClient,
    db: AsyncSession,
    tree: Tree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf = await seed_file(db, tree.owner.id, tree.target.id, "doc.pdf", FileKind.PDF)
    await commit(db)
    owner = headers_for(tree.owner)

    pw_token, _ = await link_token(
        client, owner, folder_id=tree.target.id, password="pw-1"
    )
    missing_pw = await client.get(f"/s/{pw_token}")
    assert missing_pw.status_code == 404
    assert_hardened(missing_pw)

    unknown = await client.get(f"/s/{uuid.uuid4().hex}")
    assert unknown.status_code == 404
    assert_hardened(unknown)

    bad_cursor = await client.get(
        f"/s/{pw_token}/folders/{tree.target.id}",
        params={"pw": "pw-1", "cursor": "not-a-cursor"},
    )
    assert bad_cursor.status_code == 422
    assert bad_cursor.json()["error"]["code"] == "bad_cursor"
    assert_hardened(bad_cursor)

    meta_token, _ = await link_token(
        client, owner, file_id=pdf.id, allow_download=False
    )
    forbidden = await client.get(
        f"/s/{meta_token}/files/{pdf.id}", params={"download": "true"}
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "download_forbidden"
    assert_hardened(forbidden)

    monkeypatch.setenv("PUBLIC_LINK_RATELIMIT_PER_MINUTE", "1")
    get_settings.cache_clear()
    limited_token, _ = await link_token(client, owner, folder_id=tree.target.id)
    assert (await client.get(f"/s/{limited_token}")).status_code == 200
    limited = await client.get(f"/s/{limited_token}")
    assert limited.status_code == 429
    assert limited.headers["retry-after"]
    assert_hardened(limited)


async def test_hardening_headers_are_global_with_public_surface_overrides(
    client: AsyncClient,
) -> None:
    # Phase 11: security headers (including `no-store`) are global; the /s/
    # scope additionally pins Referrer-Policy to `no-referrer` (assert_hardened).
    health = await client.get("/healthz")
    assert health.status_code == 200
    assert health.headers["cache-control"] == "no-store"
    assert health.headers["referrer-policy"] == "strict-origin-when-cross-origin"

    unauth = await client.get("/folders/root")
    assert unauth.status_code == 401
    assert unauth.headers["cache-control"] == "no-store"
    assert unauth.headers["referrer-policy"] == "strict-origin-when-cross-origin"


async def test_quarantined_file_kills_its_existing_link(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(db, tree.owner.id, tree.target.id, "q.pdf", FileKind.PDF)
    await commit(db)
    token, _ = await link_token(client, headers_for(tree.owner), file_id=file.id)

    file.status = FileStatus.QUARANTINED
    await commit(db)

    root = await client.get(f"/s/{token}")
    assert root.status_code == 404
    assert root.json()["error"]["code"] == "not_found"
    assert (await client.get(f"/s/{token}/files/{file.id}")).status_code == 404


async def test_anonymous_listing_hides_pending_failed_and_quarantined(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    done = await seed_file(db, tree.owner.id, tree.target.id, "a-done.bin")
    pending = await seed_file(
        db,
        tree.owner.id,
        tree.target.id,
        "b-pending.bin",
        status=FileStatus.PENDING_UPLOAD,
    )
    failed = await seed_file(
        db, tree.owner.id, tree.target.id, "c-failed.bin", status=FileStatus.FAILED
    )
    quarantined = await seed_file(
        db,
        tree.owner.id,
        tree.target.id,
        "d-quarantined.bin",
        status=FileStatus.QUARANTINED,
    )
    processing = await seed_file(
        db, tree.owner.id, tree.target.id, "e-processing.bin",
        status=FileStatus.PROCESSING,
    )
    uploaded = await seed_file(
        db, tree.owner.id, tree.target.id, "f-uploaded.bin",
        status=FileStatus.UPLOADED,
    )
    await commit(db)

    token, _ = await link_token(client, headers_for(tree.owner), folder_id=tree.target.id)
    listing = await client.get(f"/s/{token}/folders/{tree.target.id}")
    assert listing.status_code == 200
    names = [entry["name"] for entry in listing.json()["items"]]
    assert names == [
        "a-done.bin",
        "child",
        "e-processing.bin",
        "f-uploaded.bin",
    ]

    for hidden in (pending, failed, quarantined):
        assert (
            await client.get(f"/s/{token}/files/{hidden.id}")
        ).status_code == 404, hidden.original_name
    for visible in (done, processing, uploaded):
        assert (
            await client.get(f"/s/{token}/files/{visible.id}")
        ).status_code == 200, visible.original_name


async def test_trashed_child_and_deleted_file_are_hidden_and_revivable(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    kept = await seed_file(db, tree.owner.id, tree.target.id, "kept.bin")
    gone = await seed_file(db, tree.owner.id, tree.target.id, "gone.bin")
    await commit(db)
    token, _ = await link_token(client, headers_for(tree.owner), folder_id=tree.target.id)

    tree.child.deleted_at = datetime.now(UTC)
    gone.deleted_at = datetime.now(UTC)
    await commit(db)

    listing = await client.get(f"/s/{token}/folders/{tree.target.id}")
    assert [entry["name"] for entry in listing.json()["items"]] == ["kept.bin"]
    assert (
        await client.get(f"/s/{token}/folders/{tree.child.id}")
    ).status_code == 404
    assert (await client.get(f"/s/{token}/files/{gone.id}")).status_code == 404

    # Restore is visible on the very next request (nothing cached).
    tree.child.deleted_at = None
    gone.deleted_at = None
    await commit(db)
    restored = await client.get(f"/s/{token}/folders/{tree.target.id}")
    assert [entry["name"] for entry in restored.json()["items"]] == [
        "child",
        "gone.bin",
        "kept.bin",
    ]
    assert (await client.get(f"/s/{token}/files/{kept.id}")).status_code == 200


async def test_file_moved_out_of_subtree_404_then_back_200(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(db, tree.owner.id, tree.child.id, "mover.bin")
    await commit(db)
    token, _ = await link_token(client, headers_for(tree.owner), folder_id=tree.target.id)

    assert (await client.get(f"/s/{token}/files/{file.id}")).status_code == 200

    file.folder_id = tree.sibling.id
    await commit(db)
    assert (await client.get(f"/s/{token}/files/{file.id}")).status_code == 404

    file.folder_id = tree.child.id
    await commit(db)
    assert (await client.get(f"/s/{token}/files/{file.id}")).status_code == 200


async def test_folder_link_allow_download_false_covers_descendants(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    pdf = await seed_file(db, tree.owner.id, tree.child.id, "sub.pdf", FileKind.PDF)
    image = await seed_file(db, tree.owner.id, tree.child.id, "sub.png", FileKind.IMAGE)
    await commit(db)
    token, _ = await link_token(
        client, headers_for(tree.owner), folder_id=tree.target.id, allow_download=False
    )

    meta = await client.get(f"/s/{token}/files/{pdf.id}")
    assert meta.status_code == 200
    assert meta.json()["url"] is None
    assert meta.json()["url_expires_in"] is None
    denied = await client.get(
        f"/s/{token}/files/{pdf.id}", params={"download": "true"}
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "download_forbidden"

    inline = await client.get(f"/s/{token}/files/{image.id}")
    assert inline.status_code == 200
    assert inline.json()["url"]
    assert "response-content-disposition" not in inline.json()["url"]
    image_download = await client.get(
        f"/s/{token}/files/{image.id}", params={"download": "true"}
    )
    assert image_download.status_code == 403


async def test_quarantined_file_cannot_be_shared(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(
        db, tree.owner.id, tree.target.id, "q2.pdf", FileKind.PDF,
        status=FileStatus.QUARANTINED,
    )
    await commit(db)

    resp = await create_link(client, headers_for(tree.owner), file_id=file.id)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "target_not_shareable"
    links = (
        await db.execute(select(ShareLink).where(ShareLink.file_id == file.id))
    ).scalars().all()
    assert links == []


async def test_file_link_listing_is_keyset_and_owner_only(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(db, tree.owner.id, tree.target.id, "listed.bin")
    await commit(db)
    owner = headers_for(tree.owner)
    created = [await link_token(client, owner, file_id=file.id) for _ in range(3)]
    link_ids = [str(payload["id"]) for _, payload in created]
    url = f"/files/{file.id}/links"

    walked = await walk(client, url, headers=owner, params={"limit": 2})
    assert len(walked) == 3
    assert set(walked) == set(link_ids)

    full = (await client.get(url, headers=owner)).json()
    assert [item["id"] for item in full["items"]] == walked

    # Revoked links stay visible to the owner (with revoked_at).
    first_id = link_ids[0]
    assert (
        await client.delete(f"/links/{first_id}", headers=owner)
    ).status_code == 204
    after = (await client.get(url, headers=owner)).json()["items"]
    revoked = next(item for item in after if item["id"] == first_id)
    assert revoked["revoked_at"] is not None

    # Non-owner: same 404 as a missing target.
    assert (
        await client.get(url, headers=headers_for(tree.stranger))
    ).status_code == 404
    for bad in ({"cursor": "garbage"}, {"limit": 0}, {"limit": 101}):
        resp = await client.get(url, headers=owner, params=bad)
        assert resp.status_code == 422, bad
        if "cursor" in bad:
            assert resp.json()["error"]["code"] == "bad_cursor"


async def test_unknown_link_revoke_is_404_and_repeat_is_one_audit(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    unknown = await client.delete(f"/links/{uuid.uuid4()}", headers=owner)
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "not_found"

    _, payload = await link_token(client, owner, folder_id=tree.target.id)
    link_id = payload["id"]
    assert (await client.delete(f"/links/{link_id}", headers=owner)).status_code == 204
    assert (await client.delete(f"/links/{link_id}", headers=owner)).status_code == 204

    audits = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.action == "share.link_revoked",
                AuditLog.actor_id == tree.owner.id,
            )
        )
    ).scalars().all()
    assert len(audits) == 1


async def test_parallel_revokes_both_204_and_one_audit_row(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    _, payload = await link_token(client, owner, folder_id=tree.target.id)
    link_id = payload["id"]

    async def revoke() -> int:
        return (
            await client.delete(f"/links/{link_id}", headers=owner)
        ).status_code

    codes = await asyncio.gather(revoke(), revoke())
    assert codes == [204, 204]
    audits = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.action == "share.link_revoked",
                AuditLog.actor_id == tree.owner.id,
            )
        )
    ).scalars().all()
    assert len(audits) == 1


async def test_parallel_link_creates_two_distinct_links(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    owner = headers_for(tree.owner)

    async def create() -> dict[str, object]:
        resp = await create_link(client, owner, folder_id=tree.target.id)
        assert resp.status_code == 201
        return resp.json()

    first, second = await asyncio.gather(create(), create())
    assert first["id"] != second["id"]
    assert first["token"] != second["token"]
    rows = (
        await db.execute(
            select(ShareLink).where(ShareLink.folder_id == tree.target.id)
        )
    ).scalars().all()
    assert len(rows) == 2
    audits = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.action == "share.link_created",
                AuditLog.actor_id == tree.owner.id,
            )
        )
    ).scalars().all()
    assert len(audits) == 2


async def test_link_audit_and_logs_never_carry_the_token(
    client: AsyncClient,
    db: AsyncSession,
    tree: Tree,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    owner = headers_for(tree.owner)
    token, payload = await link_token(
        client, owner, folder_id=tree.target.id, password="pw-secret"
    )

    logged = " ".join(f"{record.msg} {record.args}" for record in caplog.records)
    assert token not in logged
    assert "pw-secret" not in logged

    rows = (
        await db.execute(
            select(AuditLog).where(AuditLog.actor_id == tree.owner.id).order_by(
                AuditLog.id
            )
        )
    ).scalars().all()
    assert rows
    for row in rows:
        detail_blob = json.dumps(row.details)
        assert token not in detail_blob
        for forbidden in ("token_hash", "password_hash", "storage_key"):
            assert forbidden not in detail_blob

    created = [row for row in rows if row.action == "share.link_created"][-1]
    assert created.details == {
        "target_type": "folder",
        "target_id": str(tree.target.id),
        "link_id": payload["id"],
        "allow_download": True,
        "has_password": True,
        "expires_at": None,
    }

    assert (
        await client.delete(f"/links/{payload['id']}", headers=owner)
    ).status_code == 204
    revoked = (
        await db.execute(
            select(AuditLog).where(
                AuditLog.action == "share.link_revoked",
                AuditLog.actor_id == tree.owner.id,
            )
        )
    ).scalars().all()[-1]
    assert revoked.details == {
        "target_type": "folder",
        "target_id": str(tree.target.id),
        "link_id": payload["id"],
    }


async def test_rate_limit_buckets_are_per_token(
    client: AsyncClient,
    db: AsyncSession,
    tree: Tree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = headers_for(tree.owner)
    token_a, _ = await link_token(client, owner, folder_id=tree.target.id)
    token_b, _ = await link_token(client, owner, folder_id=tree.target.id)

    monkeypatch.setenv("PUBLIC_LINK_RATELIMIT_PER_MINUTE", "1")
    get_settings.cache_clear()

    assert (await client.get(f"/s/{token_a}")).status_code == 200
    assert (await client.get(f"/s/{token_a}")).status_code == 429
    # A different token is a different bucket: never collateral damage.
    fresh = await client.get(f"/s/{token_b}")
    assert fresh.status_code == 200
    assert_hardened(fresh)


async def test_wrong_password_brute_force_hits_429(
    client: AsyncClient,
    db: AsyncSession,
    tree: Tree,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await commit(db)
    token, _ = await link_token(
        client, headers_for(tree.owner), folder_id=tree.target.id, password="good-pw"
    )
    monkeypatch.setenv("PUBLIC_LINK_RATELIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()

    first = await client.get(f"/s/{token}", params={"pw": "guess-1"})
    second = await client.get(f"/s/{token}", params={"pw": "guess-2"})
    third = await client.get(f"/s/{token}", params={"pw": "guess-3"})
    assert [first.status_code, second.status_code] == [404, 404]
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limited"
    assert_hardened(third)


async def test_public_listing_cursor_round_trip_and_limits(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    await seed_file(db, tree.owner.id, tree.target.id, "a|b|c.txt")
    await seed_file(db, tree.owner.id, tree.target.id, "z.txt")
    await commit(db)
    token, _ = await link_token(client, headers_for(tree.owner), folder_id=tree.target.id)
    url = f"/s/{token}/folders/{tree.target.id}"

    walked = await walk(client, url, params={"limit": 1}, key="name")
    assert walked == ["a|b|c.txt", "child", "z.txt"]

    for bad in ({"limit": 0}, {"limit": 101}):
        resp = await client.get(url, params=bad)
        assert resp.status_code == 422, bad
    assert (await client.get(url, params={"pw": "x" * 129})).status_code == 422
    assert_hardened(await client.get(url, params={"limit": 1}))


async def test_public_children_tie_break_is_deterministic(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    # Same name across types AND across rows of the same type: only the
    # (name, item_type, item_id) tie-break keeps the walk stable.
    await seed_file(db, tree.owner.id, tree.target.id, "same")
    await seed_file(db, tree.owner.id, tree.target.id, "same")
    folder = await seed_folder(db, tree.owner.id, parent_id=tree.target.id, name="same")
    await commit(db)
    token, _ = await link_token(client, headers_for(tree.owner), folder_id=tree.target.id)
    url = f"/s/{token}/folders/{tree.target.id}"

    walked = await walk(client, url, params={"limit": 1})
    assert len(walked) == 4  # two files + one folder named "same" + tree.child
    assert len(set(walked)) == 4
    assert str(folder.id) in walked
    assert str(tree.child.id) in walked

    repeat = await walk(client, url, params={"limit": 1})
    assert repeat == walked  # deterministic ordering across identical requests
    full = (await client.get(url)).json()["items"]
    assert [item["id"] for item in full] == walked


async def test_absent_file_id_on_a_file_link_is_404(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(db, tree.owner.id, tree.target.id, "one.bin")
    await commit(db)
    token, _ = await link_token(client, headers_for(tree.owner), file_id=file.id)
    assert (
        await client.get(f"/s/{token}/files/{MISSING_TARGET}")
    ).status_code == 404
    # The link's own file id (which the client already knows) still works.
    assert (await client.get(f"/s/{token}/files/{file.id}")).status_code == 200
