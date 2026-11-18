"""Phase 9: search never shows a file the actor cannot already open.

The endpoint has four ways to widen a query — text, `kind`, `label`,
`folder_id` — and the access predicate must hold for every combination. These
tests attack one dimension at a time (text, direct file grant, inherited
folder grant, trash, quarantine, revocation) and then combine them, because an
OR composed with an IN is exactly where a leak hides.

Every denial is an empty page (search is a collection, so there is no object
whose existence a 404 could confirm) except for the two *resource* filters: an
unreachable `folder_id` and a label the actor does not own are 404 — identical
to each other and to a missing id.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    FileKind,
    FileLabel,
    FileStatus,
    Label,
    LabelKind,
    PermissionRole,
)
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_user,
)
from tests.authz_matrix.sharing_helpers import seed_file
from tests.search.conftest import seed_grant

SECRET = "top-secret-plans.pdf"


async def _names(
    client: AsyncClient, headers: dict[str, str], **params: object
) -> list[str]:
    resp = await client.get("/search", headers=headers, params=params)
    assert resp.status_code == 200, resp.text
    return [item["name"] for item in resp.json()["items"]]


async def _seed_label(
    db: AsyncSession, user_id: uuid.UUID, name: str = "finance"
) -> Label:
    label = Label(user_id=user_id, name=name, kind=LabelKind.DOC_TOPIC)
    db.add(label)
    await db.flush()
    return label


async def test_stranger_finds_nothing_through_any_filter(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(db, tree.owner.id, tree.target.id, SECRET, FileKind.PDF)
    label = await _seed_label(db, tree.owner.id)
    db.add(FileLabel(file_id=file.id, label_id=label.id, confidence=0.9))
    await commit(db)
    stranger = headers_for(tree.stranger)

    # Every text shape: exact, partial, typo, case change.
    for q in ("top-secret-plans", "secret", "topsecretplans", "SECRET"):
        assert await _names(client, stranger, q=q) == []
    # Filter-only shapes.
    assert await _names(client, stranger, kind="pdf") == []
    assert await _names(client, stranger, q="secret", kind="pdf") == []
    # The two resource filters must 404, not silently return an empty page.
    for params in (
        {"folder_id": str(tree.target.id)},
        {"label": str(label.id)},
        {"q": "secret", "folder_id": str(tree.target.id)},
        {"q": "secret", "label": str(label.id)},
    ):
        resp = await client.get("/search", headers=stranger, params=params)
        assert resp.status_code == 404, params
        assert resp.json()["error"]["code"] == "not_found"

    # Control: the owner does find it, so the blank results above are access,
    # not a broken query.
    assert await _names(client, headers_for(tree.owner), q="secret") == [SECRET]


async def test_direct_file_grant_is_searchable_then_revoked(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(db, tree.owner.id, tree.target.id, SECRET, FileKind.PDF)
    await commit(db)
    grant = await seed_grant(db, tree.stranger.id, PermissionRole.VIEWER, file)
    await commit(db)
    stranger = headers_for(tree.stranger)

    assert await _names(client, stranger, q="secret") == [SECRET]
    assert await _names(client, stranger, kind="pdf") == [SECRET]
    # A file grant does not make the containing folder browsable.
    resp = await client.get(
        "/search", headers=stranger, params={"folder_id": str(tree.target.id)}
    )
    assert resp.status_code == 404

    await db.delete(grant)
    await commit(db)
    assert await _names(client, stranger, q="secret") == []
    assert await _names(client, stranger, kind="pdf") == []


async def test_inherited_grant_searches_the_whole_subtree_only(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    deep = await seed_file(
        db, tree.owner.id, tree.child.id, "deep-quarterly.pdf", FileKind.PDF
    )
    await seed_file(
        db, tree.owner.id, tree.sibling.id, "sibling-quarterly.pdf", FileKind.PDF
    )
    await seed_grant(db, tree.stranger.id, PermissionRole.VIEWER, tree.target)
    await commit(db)
    stranger = headers_for(tree.stranger)

    assert await _names(client, stranger, q="quarterly") == ["deep-quarterly.pdf"]
    assert await _names(client, stranger, q="", folder_id=str(tree.child.id)) == [
        "deep-quarterly.pdf"
    ]
    # A sibling folder is outside the granted subtree: 404, not an empty page.
    resp = await client.get(
        "/search", headers=stranger, params={"folder_id": str(tree.sibling.id)}
    )
    assert resp.status_code == 404
    # The file is reachable, not merely listed.
    assert (await client.get(f"/files/{deep.id}", headers=stranger)).status_code == 200


async def test_text_inside_extracted_text_is_searchable_through_a_grant(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(
        db, tree.owner.id, tree.child.id, "scan-0001.pdf", FileKind.PDF
    )
    file.extracted_text = "invoice from acme for hosting"
    await seed_grant(db, tree.stranger.id, PermissionRole.VIEWER, tree.target)
    await commit(db)

    assert await _names(client, headers_for(tree.stranger), q="acme") == [
        "scan-0001.pdf"
    ]


async def test_grant_under_a_trashed_ancestor_is_hidden_until_restore(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    await seed_file(db, tree.owner.id, tree.child.id, SECRET, FileKind.PDF)
    await seed_grant(db, tree.stranger.id, PermissionRole.VIEWER, tree.child)
    await commit(db)
    stranger = headers_for(tree.stranger)
    assert await _names(client, stranger, q="secret") == [SECRET]

    tree.target.deleted_at = datetime.now(UTC)
    await commit(db)
    assert await _names(client, stranger, q="secret") == []

    tree.target.deleted_at = None
    await commit(db)
    assert await _names(client, stranger, q="secret") == [SECRET]


async def test_trashing_the_granted_folder_hides_its_contents(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    await seed_file(db, tree.owner.id, tree.child.id, SECRET, FileKind.PDF)
    await seed_grant(db, tree.stranger.id, PermissionRole.VIEWER, tree.target)
    await commit(db)
    stranger = headers_for(tree.stranger)
    owner = headers_for(tree.owner)

    tree.target.deleted_at = datetime.now(UTC)
    await commit(db)
    assert await _names(client, stranger, q="secret") == []
    # The owner keeps the RESTORE right, but the file is in the trash: it must
    # not resurface in search until restored.
    assert await _names(client, owner, q="secret") == []

    tree.target.deleted_at = None
    await commit(db)
    assert await _names(client, stranger, q="secret") == [SECRET]


async def test_owner_trashed_file_and_folder_contents_are_hidden(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    direct = await seed_file(
        db, tree.owner.id, tree.target.id, "owned-report.pdf", FileKind.PDF
    )
    await seed_file(
        db, tree.owner.id, tree.child.id, "nested-report.pdf", FileKind.PDF
    )
    await commit(db)
    owner = headers_for(tree.owner)
    assert set(await _names(client, owner, q="report")) == {
        "owned-report.pdf",
        "nested-report.pdf",
    }

    direct.deleted_at = datetime.now(UTC)
    tree.child.deleted_at = datetime.now(UTC)  # only the folder is flagged
    await commit(db)
    assert await _names(client, owner, q="report") == []

    direct.deleted_at = None
    tree.child.deleted_at = None
    await commit(db)
    assert set(await _names(client, owner, q="report")) == {
        "owned-report.pdf",
        "nested-report.pdf",
    }


async def test_quarantined_hidden_but_pending_and_failed_stay_searchable(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    quarantined = await seed_file(
        db,
        tree.owner.id,
        tree.target.id,
        "bad-scan.pdf",
        FileKind.PDF,
        status=FileStatus.QUARANTINED,
    )
    pending = await seed_file(
        db,
        tree.owner.id,
        tree.target.id,
        "pending-scan.pdf",
        FileKind.PDF,
        status=FileStatus.PENDING_UPLOAD,
    )
    await seed_file(
        db,
        tree.owner.id,
        tree.target.id,
        "failed-scan.pdf",
        FileKind.PDF,
        status=FileStatus.FAILED,
    )
    await commit(db)
    owner = headers_for(tree.owner)

    found = set(await _names(client, owner, q="scan"))
    assert "bad-scan.pdf" not in found
    assert {"pending-scan.pdf", "failed-scan.pdf"} <= found

    # A hit is a pointer, not a grant: the quarantined file still 404s where
    # bytes are involved, and the pending one keeps the Phase 5 behavior.
    assert (await client.get(f"/files/{quarantined.id}", headers=owner)).status_code == 404
    assert (await client.get(f"/files/{pending.id}", headers=owner)).status_code == 200


async def test_identical_names_never_cross_accounts(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    mine = await seed_file(db, tree.owner.id, tree.target.id, "report.pdf", FileKind.PDF)
    theirs = await seed_file(db, tree.stranger.id, None, "report.pdf", FileKind.PDF)
    await commit(db)

    owner_hits = (
        await client.get(
            "/search", headers=headers_for(tree.owner), params={"q": "report"}
        )
    ).json()["items"]
    stranger_hits = (
        await client.get(
            "/search", headers=headers_for(tree.stranger), params={"q": "report"}
        )
    ).json()["items"]
    assert [item["id"] for item in owner_hits] == [str(mine.id)]
    assert [item["id"] for item in stranger_hits] == [str(theirs.id)]


async def test_revoked_file_grant_disappears_on_the_next_query(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(db, tree.owner.id, tree.target.id, SECRET, FileKind.PDF)
    grant = await seed_grant(db, tree.stranger.id, PermissionRole.EDITOR, file)
    await commit(db)
    stranger = headers_for(tree.stranger)
    assert await _names(client, stranger, q="secret") == [SECRET]

    await db.delete(grant)
    await commit(db)
    assert await _names(client, stranger, q="secret") == []


async def test_search_requires_authentication(client: AsyncClient) -> None:
    resp = await client.get("/search", params={"q": "anything"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"


async def test_parent_and_sibling_scopes_are_not_browsable_by_a_granteee(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """A grant on `target` must not turn `target`'s PARENT or SIBLING into a
    browsable scope: `folder_id` is access-checked, not merely a filter."""
    await seed_file(db, tree.owner.id, tree.parent.id, "parent-doc.pdf", FileKind.PDF)
    await seed_file(db, tree.owner.id, tree.sibling.id, "sibling-doc.pdf", FileKind.PDF)
    await seed_grant(db, tree.stranger.id, PermissionRole.VIEWER, tree.target)
    await commit(db)
    stranger = headers_for(tree.stranger)

    assert await _names(client, stranger, q="doc") == []
    for folder in (tree.parent.id, tree.sibling.id):
        resp = await client.get(
            "/search", headers=stranger, params={"folder_id": str(folder)}
        )
        assert resp.status_code == 404


async def test_a_second_accounts_label_cannot_filter_your_files(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """Labels are per-user rows; the filter is resolved against the ACTOR, so
    someone else's label id is a 404 even though the id is real."""
    await seed_file(db, tree.owner.id, tree.target.id, "ledger.pdf", FileKind.PDF)
    owner_label = await _seed_label(db, tree.owner.id)
    stranger = await seed_user(db)
    await commit(db)

    resp = await client.get(
        "/search", headers=headers_for(stranger), params={"label": str(owner_label.id)}
    )
    assert resp.status_code == 404
