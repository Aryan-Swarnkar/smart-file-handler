"""Phase 8: public share links — lifecycle, anonymous surface, 404 family.

Locked decisions (Plan review): the token is shown ONCE (sha256 at rest);
`pw` travels per request; revoked/expired/wrong-password/unknown are the SAME
404; folder links reach descendants only; allow_download=False means
metadata-only for non-images; anonymous responses carry Referrer-Policy
no-referrer + Cache-Control no-store; downloads are 300s presigned GETs.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.models import File, FileKind, FileStatus, PermissionRole, ShareLink
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_grant,
    seed_user,
)


async def _seed_file(
    db: AsyncSession,
    owner_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    name: str,
    kind: FileKind,
    *,
    status: FileStatus = FileStatus.DONE,
) -> File:
    file = File(
        user_id=owner_id,
        folder_id=folder_id,
        original_name=name,
        mime_type="application/pdf" if kind is FileKind.PDF else "image/png",
        size_bytes=123,
        storage_key=f"{owner_id}/{uuid.uuid4()}",
        kind=kind,
        status=status,
    )
    db.add(file)
    await db.flush()
    return file


async def _create_link(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    folder_id: uuid.UUID | None = None,
    file_id: uuid.UUID | None = None,
    **body: object,
) -> Response:
    target = f"folders/{folder_id}" if folder_id else f"files/{file_id}"
    return await client.post(f"/{target}/links", headers=headers, json=body)


def _assert_hardened(resp: Response) -> None:
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"


async def test_link_creation_shows_token_once_and_hashes_it(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    headers = headers_for(tree.owner)
    resp = await _create_link(client, headers, folder_id=tree.target.id)
    assert resp.status_code == 201
    body = resp.json()
    token = body["token"]
    assert len(token) >= 40
    assert body["url"] == f"/s/{token}"
    assert body["allow_download"] is True
    assert body["has_password"] is False
    assert body["revoked_at"] is None

    expected_hash = hashlib.sha256(token.encode()).hexdigest()
    link = (
        await db.execute(
            select(ShareLink).where(ShareLink.token_hash == expected_hash)
        )
    ).scalar_one()
    assert link.token_hash != token
    assert len(link.token_hash) == 64
    assert link.password_hash is None

    listed = await client.get(f"/folders/{tree.target.id}/links", headers=headers)
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) == 1
    assert "token" not in items[0]
    assert items[0]["id"] == str(link.id)


async def test_link_management_is_owner_only(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    editor = await seed_user(db)
    await seed_grant(db, editor.id, PermissionRole.EDITOR, tree.target)
    await commit(db)

    # Stranger and editor both get the same 404 as a missing target.
    assert (
        await _create_link(
            client, headers_for(tree.stranger), folder_id=tree.target.id
        )
    ).status_code == 404
    assert (
        await _create_link(client, headers_for(editor), folder_id=tree.target.id)
    ).status_code == 404
    assert (
        await client.get(
            f"/folders/{tree.target.id}/links",
            headers=headers_for(tree.stranger),
        )
    ).status_code == 404

    created = (
        await _create_link(client, headers_for(tree.owner), folder_id=tree.target.id)
    ).json()
    link_id = created["id"]

    assert (
        await client.delete(
            f"/links/{link_id}", headers=headers_for(tree.stranger)
        )
    ).status_code == 404

    revoked = await client.delete(
        f"/links/{link_id}", headers=headers_for(tree.owner)
    )
    assert revoked.status_code == 204
    again = await client.delete(
        f"/links/{link_id}", headers=headers_for(tree.owner)
    )
    assert again.status_code == 204  # idempotent

    listed = await client.get(f"/folders/{tree.target.id}/links", headers=headers_for(tree.owner))
    assert listed.json()["items"][0]["revoked_at"] is not None


async def test_anonymous_folder_browse_is_subtree_scoped(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    pdf = await _seed_file(db, tree.owner.id, tree.target.id, "b-report.pdf", FileKind.PDF)
    image = await _seed_file(db, tree.owner.id, tree.child.id, "a-photo.png", FileKind.IMAGE)
    outside = await _seed_file(db, tree.owner.id, tree.sibling.id, "outside.bin", FileKind.OTHER)
    await commit(db)

    created = (
        await _create_link(client, headers_for(tree.owner), folder_id=tree.target.id)
    ).json()
    token = created["token"]

    root = await client.get(f"/s/{token}")
    assert root.status_code == 200
    _assert_hardened(root)
    root_body = root.json()
    assert root_body["kind"] == "folder"
    assert root_body["folder"]["id"] == str(tree.target.id)
    assert root_body["file"] is None

    listing = await client.get(f"/s/{token}/folders/{tree.target.id}")
    assert listing.status_code == 200
    _assert_hardened(listing)
    entries = listing.json()["items"]
    assert [entry["id"] for entry in entries] == [str(pdf.id), str(tree.child.id)]
    assert entries[0]["type"] == "file" and entries[0]["mime_type"] == "application/pdf"
    assert entries[1]["type"] == "folder"

    nested = await client.get(f"/s/{token}/folders/{tree.child.id}")
    assert nested.status_code == 200
    assert [entry["id"] for entry in nested.json()["items"]] == [str(image.id)]

    # Sibling / parent / root are outside the link's subtree — identical 404.
    for folder_id in (tree.sibling.id, tree.parent.id, tree.root.id):
        denied = await client.get(f"/s/{token}/folders/{folder_id}")
        assert denied.status_code == 404, folder_id
        assert denied.json()["error"]["code"] == "not_found"

    # File access mirrors the subtree rule.
    ok = await client.get(f"/s/{token}/files/{pdf.id}")
    assert ok.status_code == 200
    _assert_hardened(ok)
    body = ok.json()
    assert body["url"] and body["url_expires_in"] == 300
    assert "response-content-disposition" in body["url"]  # pdf = attachment
    assert "attachment" in body["url"].lower()

    inline = await client.get(f"/s/{token}/files/{image.id}")
    assert inline.status_code == 200
    assert "response-content-disposition" not in inline.json()["url"]

    denied_file = await client.get(f"/s/{token}/files/{outside.id}")
    assert denied_file.status_code == 404


async def test_file_link_root_and_wrong_route_family(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    pdf = await _seed_file(db, tree.owner.id, tree.target.id, "root.pdf", FileKind.PDF)
    other = await _seed_file(db, tree.owner.id, tree.target.id, "other.pdf", FileKind.PDF)
    await commit(db)
    created = (
        await _create_link(client, headers_for(tree.owner), file_id=pdf.id)
    ).json()
    token = created["token"]

    root = await client.get(f"/s/{token}")
    assert root.status_code == 200
    body = root.json()
    assert body["kind"] == "file"
    assert body["file"]["id"] == str(pdf.id)
    assert body["file"]["url"]

    same = await client.get(f"/s/{token}/files/{pdf.id}")
    assert same.status_code == 200
    assert (await client.get(f"/s/{token}/files/{other.id}")).status_code == 404
    # A file link exposes no folder surface at all.
    assert (await client.get(f"/s/{token}/folders/{tree.target.id}")).status_code == 404


async def test_password_is_required_per_request(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    await commit(db)
    created = (
        await _create_link(
            client,
            headers_for(tree.owner),
            folder_id=tree.target.id,
            password="s3cret-pass",
        )
    ).json()
    token = created["token"]
    assert created["has_password"] is True

    assert (await client.get(f"/s/{token}")).status_code == 404
    assert (await client.get(f"/s/{token}", params={"pw": "wrong"})).status_code == 404
    ok = await client.get(f"/s/{token}", params={"pw": "s3cret-pass"})
    assert ok.status_code == 200
    # ... and every descendant route re-checks it (no session state).
    assert (
        await client.get(f"/s/{token}/folders/{tree.target.id}", params={"pw": "x"})
    ).status_code == 404
    assert (
        await client.get(
            f"/s/{token}/folders/{tree.target.id}", params={"pw": "s3cret-pass"}
        )
    ).status_code == 200


async def test_expiry_past_is_422_and_expired_link_is_404(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    rejected = await _create_link(
        client, headers_for(tree.owner), folder_id=tree.target.id, expires_at=past
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "expires_in_past"

    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    created = await _create_link(
        client, headers_for(tree.owner), folder_id=tree.target.id, expires_at=future
    )
    assert created.status_code == 201
    token = created.json()["token"]
    assert (await client.get(f"/s/{token}")).status_code == 200

    # Force the clock past the deadline in the DB (no sleeping in tests).
    await db.execute(
        text(
            "UPDATE share_links SET expires_at = now() - interval '1 minute' "
            "WHERE id = :id"
        ),
        {"id": created.json()["id"]},
    )
    await commit(db)
    expired = await client.get(f"/s/{token}")
    assert expired.status_code == 404
    assert expired.json()["error"]["code"] == "not_found"


async def test_identical_404_family(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """Unknown / revoked / expired / wrong-password must be indis-
    tinguishable: same status, code and message."""
    created = (
        await _create_link(
            client, headers_for(tree.owner), folder_id=tree.target.id, password="pw-1"
        )
    ).json()
    token = created["token"]

    wrong_pw = await client.get(f"/s/{token}", params={"pw": "nope"})

    revoked_token = (
        await _create_link(client, headers_for(tree.owner), folder_id=tree.target.id)
    ).json()
    await client.delete(
        f"/links/{revoked_token['id']}", headers=headers_for(tree.owner)
    )
    revoked = await client.get(f"/s/{revoked_token['token']}")

    expired_token = (
        await _create_link(client, headers_for(tree.owner), folder_id=tree.target.id)
    ).json()
    await db.execute(
        text(
            "UPDATE share_links SET expires_at = now() - interval '1 minute' "
            "WHERE id = :id"
        ),
        {"id": expired_token["id"]},
    )
    await commit(db)
    expired = await client.get(f"/s/{expired_token['token']}")

    unknown = await client.get(f"/s/{uuid.uuid4().hex}{uuid.uuid4().hex}")

    signatures = {
        (resp.status_code, resp.json()["error"]["code"], resp.json()["error"]["message"])
        for resp in (wrong_pw, revoked, expired, unknown)
    }
    assert signatures == {(404, "not_found", "Resource not found.")}


async def test_trashed_target_kills_the_link(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    pdf = await _seed_file(db, tree.owner.id, tree.target.id, "f.pdf", FileKind.PDF)
    await commit(db)
    folder_token = (
        await _create_link(client, headers_for(tree.owner), folder_id=tree.target.id)
    ).json()["token"]
    file_token = (
        await _create_link(client, headers_for(tree.owner), file_id=pdf.id)
    ).json()["token"]

    # Trashed ANCESTOR hides the linked folder (non-owner rule, applied to
    # anonymous viewers by construction).
    tree.parent.deleted_at = datetime.now(UTC)
    await commit(db)
    assert (await client.get(f"/s/{folder_token}")).status_code == 404
    assert (
        await client.get(f"/s/{folder_token}/folders/{tree.target.id}")
    ).status_code == 404
    assert (await client.get(f"/s/{file_token}")).status_code == 404

    # Restoring the ancestor revives it (validity is never cached).
    tree.parent.deleted_at = None
    await commit(db)
    assert (await client.get(f"/s/{folder_token}")).status_code == 200

    # Trashing the target itself is the same 404.
    tree.target.deleted_at = datetime.now(UTC)
    await commit(db)
    assert (await client.get(f"/s/{folder_token}")).status_code == 404


async def test_allow_download_false_is_metadata_only_for_non_images(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    pdf = await _seed_file(db, tree.owner.id, tree.target.id, "no-dl.pdf", FileKind.PDF)
    image = await _seed_file(db, tree.owner.id, tree.target.id, "view.png", FileKind.IMAGE)
    await commit(db)

    pdf_token = (
        await _create_link(
            client,
            headers_for(tree.owner),
            file_id=pdf.id,
            allow_download=False,
        )
    ).json()["token"]
    root = (await client.get(f"/s/{pdf_token}")).json()
    assert root["file"]["url"] is None
    assert root["file"]["url_expires_in"] is None
    detail = (await client.get(f"/s/{pdf_token}/files/{pdf.id}")).json()
    assert detail["url"] is None
    forbidden = await client.get(
        f"/s/{pdf_token}/files/{pdf.id}", params={"download": "true"}
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "download_forbidden"

    # Images stay viewable inline: rendering is not a download.
    image_token = (
        await _create_link(
            client,
            headers_for(tree.owner),
            file_id=image.id,
            allow_download=False,
        )
    ).json()["token"]
    view = (await client.get(f"/s/{image_token}/files/{image.id}")).json()
    assert view["url"] and "response-content-disposition" not in view["url"]
    assert (await client.get(
        f"/s/{image_token}/files/{image.id}", params={"download": "true"}
    )).status_code == 403

    # allow_download=True (default): non-images are attachments; an explicit
    # download of an image also becomes an attachment.
    pdf_allowed = (
        await _create_link(client, headers_for(tree.owner), file_id=pdf.id)
    ).json()["token"]
    allowed = (await client.get(f"/s/{pdf_allowed}/files/{pdf.id}")).json()
    assert "response-content-disposition" in allowed["url"]

    image_allowed = (
        await _create_link(client, headers_for(tree.owner), file_id=image.id)
    ).json()["token"]
    forced = (
        await client.get(
            f"/s/{image_allowed}/files/{image.id}", params={"download": "true"}
        )
    ).json()
    assert "response-content-disposition" in forced["url"]


async def test_public_link_rate_limit(
    client: AsyncClient, db: AsyncSession, tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    await commit(db)
    token = (
        await _create_link(client, headers_for(tree.owner), folder_id=tree.target.id)
    ).json()["token"]

    monkeypatch.setenv("PUBLIC_LINK_RATELIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()

    codes = [(await client.get(f"/s/{token}")).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    limited = await client.get(f"/s/{token}")
    assert limited.headers["retry-after"]


async def test_share_by_email_rate_limit(
    client: AsyncClient, db: AsyncSession, tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    grantee = await seed_user(db)
    await commit(db)
    monkeypatch.setenv("SHARE_EMAIL_RATELIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()

    headers = headers_for(tree.owner)
    first = await client.post(
        f"/folders/{tree.target.id}/grants",
        headers=headers,
        json={"email": grantee.email, "role": "viewer"},
    )
    assert first.status_code == 201
    duplicate = await client.post(
        f"/folders/{tree.target.id}/grants",
        headers=headers,
        json={"email": grantee.email, "role": "viewer"},
    )
    assert duplicate.status_code == 409
    third = await client.post(
        f"/folders/{tree.target.id}/grants",
        headers=headers,
        json={"email": grantee.email, "role": "viewer"},
    )
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limited"
    assert third.headers["retry-after"]
