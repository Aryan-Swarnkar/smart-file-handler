"""Phase 9: the query itself — matching, ranking, filtering, pagination.

Search has two arms (full-text over name + extracted text, trigram over the
name), one rank function, and a four-part keyset cursor. The interesting
failure modes are not "does it return something" but:

- does a stored `extracted_text` write (the worker's path) immediately make
  the file findable — the generated column must do the work, never a manual
  vector update;
- do trigram-only hits (typos, rank 0) order below real full-text hits;
- is the 3-character trigram gate real (2 chars would match half the drive);
- is a walk with duplicate ranks/names/timestamps stable and duplicate-free;
- does a cursor minted for one query stay harmless when replayed against
  another (it must only ever filter, never widen).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FileKind, FileLabel, Label, LabelKind
from app.repositories.files import FileRepository
from tests.authz_matrix.conftest import (
    Tree,
    commit,
    headers_for,
    seed_folder,
)
from tests.authz_matrix.sharing_helpers import seed_file, walk


def _ago(hours: int) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)


async def test_fts_covers_name_and_extracted_text(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    await seed_file(db, tree.owner.id, tree.target.id, "untitled.txt")
    scoped = await seed_file(db, tree.owner.id, tree.target.id, "report.pdf", FileKind.PDF)
    scoped.extracted_text = "quantum entanglement notes"
    await commit(db)
    owner = headers_for(tree.owner)

    hits = (await client.get("/search", headers=owner, params={"q": "entanglement"})).json()
    assert [item["name"] for item in hits["items"]] == ["report.pdf"]
    # Case-insensitive, and the name arm works on its own.
    assert [
        i["name"]
        for i in (await client.get("/search", headers=owner, params={"q": "REPORT"})).json()[
            "items"
        ]
    ] == ["report.pdf"]


async def test_worker_text_write_updates_the_generated_vector(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    """The PDF pipeline writes extracted_text through set_pdf_text; the
    GENERATED column must pick it up in the same row write, with no vector
    maintenance anywhere in application code."""
    file = await seed_file(db, tree.owner.id, tree.target.id, "resume.pdf", FileKind.PDF)
    await commit(db)
    owner = headers_for(tree.owner)
    assert (
        await client.get("/search", headers=owner, params={"q": "kubernetes"})
    ).json()["items"] == []

    written = await FileRepository(db).set_pdf_text(
        file.id, extracted_text="kubernetes and terraform", doc_topic="work"
    )
    await commit(db)
    assert written == 1

    hits = (await client.get("/search", headers=owner, params={"q": "terraform"})).json()[
        "items"
    ]
    assert [item["id"] for item in hits] == [str(file.id)]


async def test_trigram_catches_a_typo_and_ranks_below_real_hits(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    exact = await seed_file(
        db, tree.owner.id, tree.target.id, "Quarterly Report.pdf", FileKind.PDF
    )
    await seed_file(db, tree.owner.id, tree.target.id, "Budget draft.pdf", FileKind.PDF)
    await commit(db)
    owner = headers_for(tree.owner)

    # "Quaterly" (one transposed letter) is not a full-text token: only the
    # trigram arm can find it — and it must, at rank 0.
    typo = (await client.get("/search", headers=owner, params={"q": "Quaterly"})).json()
    assert [item["id"] for item in typo["items"]] == [str(exact.id)]
    assert typo["items"][0]["rank"] == 0.0
    assert typo["items"][0]["name"] == "Quarterly Report.pdf"

    # Add a file whose NAME carries the misspelling: with the correctly
    # spelled query it is a trigram-only hit and must rank below the FTS hit.
    typo_named = await seed_file(
        db, tree.owner.id, tree.target.id, "Quaterly draft.pdf", FileKind.PDF
    )
    await commit(db)
    ranked = (await client.get("/search", headers=owner, params={"q": "Quarterly"})).json()[
        "items"
    ]
    assert [item["id"] for item in ranked] == [str(exact.id), str(typo_named.id)]
    assert ranked[0]["rank"] > ranked[1]["rank"]
    assert ranked[1]["rank"] == 0.0


async def test_two_character_queries_skip_the_trigram_arm(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    await seed_file(db, tree.owner.id, tree.target.id, "quarterly.pdf", FileKind.PDF)
    await commit(db)
    owner = headers_for(tree.owner)

    assert (await client.get("/search", headers=owner, params={"q": "qu"})).json()[
        "items"
    ] == []
    # 3+ characters with a typo still finds it: the gate is length, not luck.
    assert len(
        (await client.get("/search", headers=owner, params={"q": "quartrly"})).json()[
            "items"
        ]
    ) == 1


async def test_filter_only_browse_is_newest_first(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    older = await seed_file(db, tree.owner.id, tree.target.id, "camera-old.png", FileKind.IMAGE)
    newer = await seed_file(db, tree.owner.id, tree.target.id, "camera-new.png", FileKind.IMAGE)
    other = await seed_file(db, tree.owner.id, tree.target.id, "doc.pdf", FileKind.PDF)
    older.created_at = _ago(3)
    newer.created_at = _ago(1)
    other.created_at = _ago(2)
    await commit(db)
    owner = headers_for(tree.owner)

    page = (await client.get("/search", headers=owner, params={"kind": "image"})).json()
    assert [item["name"] for item in page["items"]] == ["camera-new.png", "camera-old.png"]
    assert all(item["rank"] == 0.0 for item in page["items"])
    assert all(item["kind"] == "image" for item in page["items"])


async def test_kind_filter_rejects_unknown_values(
    client: AsyncClient, tree: Tree
) -> None:
    owner = headers_for(tree.owner)
    for bad in ("document", "pdf,image"):
        resp = await client.get("/search", headers=owner, params={"kind": bad})
        assert resp.status_code == 422, bad
        assert resp.json()["error"]["code"] == "bad_filter"
    # Empty kind means "no filter" — with nothing else that is empty_query.
    resp = await client.get("/search", headers=owner, params={"kind": ""})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "empty_query"


async def test_label_filter_is_scoped_and_actor_owned(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    wanted = await seed_file(db, tree.owner.id, tree.target.id, "ledger.pdf", FileKind.PDF)
    await seed_file(db, tree.owner.id, tree.target.id, "poster.png", FileKind.IMAGE)
    label = Label(user_id=tree.owner.id, name="finance", kind=LabelKind.DOC_TOPIC)
    db.add(label)
    await db.flush()
    db.add(FileLabel(file_id=wanted.id, label_id=label.id, confidence=0.8))
    await commit(db)
    owner = headers_for(tree.owner)

    hits = (await client.get("/search", headers=owner, params={"label": str(label.id)})).json()
    assert [item["id"] for item in hits["items"]] == [str(wanted.id)]

    # Unknown id and someone else's id are the same 404.
    stranger = headers_for(tree.stranger)
    for missing in (uuid.uuid4(), label.id):
        resp = await client.get(
            "/search", headers=stranger, params={"label": str(missing)}
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"


async def test_folder_filter_limits_to_the_subtree(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    await seed_file(db, tree.owner.id, tree.target.id, "outer.pdf", FileKind.PDF)
    inner = await seed_file(db, tree.owner.id, tree.child.id, "inner.pdf", FileKind.PDF)
    deep = await seed_folder(db, tree.owner.id, parent_id=tree.child.id, name="deeper")
    await seed_file(db, tree.owner.id, deep.id, "deepest.pdf", FileKind.PDF)
    await commit(db)
    owner = headers_for(tree.owner)

    hits = (
        await client.get("/search", headers=owner, params={"folder_id": str(tree.child.id)})
    ).json()["items"]
    assert {item["name"] for item in hits} == {"inner.pdf", "deepest.pdf"}
    assert str(inner.id) in {item["id"] for item in hits}


async def test_pagination_is_stable_with_duplicate_ranks_names_and_times(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    same_time = _ago(1)
    for _ in range(5):
        file = await seed_file(db, tree.owner.id, tree.child.id, "same.txt")
        file.created_at = same_time
    await commit(db)
    owner = headers_for(tree.owner)
    url = "/search"
    params = {"q": "same", "limit": 100}

    unpaginated = await walk(client, url, headers=owner, params=params, key="id")
    assert len(unpaginated) == 5
    assert len(set(unpaginated)) == 5

    first = await walk(client, url, headers=owner, params={**params, "limit": 1}, key="id")
    second = await walk(client, url, headers=owner, params={**params, "limit": 1}, key="id")
    assert first == unpaginated
    assert second == unpaginated


async def test_cursor_from_a_different_query_leaks_nothing(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    for name in ("alpha-one.txt", "alpha-two.txt", "beta-one.txt", "beta-two.txt"):
        await seed_file(db, tree.owner.id, tree.target.id, name)
        await seed_file(db, tree.owner.id, tree.target.id, f"copy-{name}")
    await commit(db)
    owner = headers_for(tree.owner)

    alpha = (
        await client.get("/search", headers=owner, params={"q": "alpha", "limit": 1})
    ).json()
    cursor = alpha["next_cursor"]
    assert cursor
    first_alpha = alpha["items"][0]["id"]

    # Same query, same cursor: the walk advances (the cursor is honored).
    rest = (
        await client.get("/search", headers=owner, params={"q": "alpha", "cursor": cursor})
    ).json()
    assert rest["items"]
    assert first_alpha not in {item["id"] for item in rest["items"]}

    # Replayed against another query it may only ever NARROW: every row that
    # comes back still matches the new query, and no alpha row sneaks in.
    replayed = await client.get(
        "/search", headers=owner, params={"q": "beta", "cursor": cursor}
    )
    assert replayed.status_code == 200
    names = [item["name"] for item in replayed.json()["items"]]
    assert all("alpha" not in name for name in names)
    assert all("beta" in name or name.startswith("copy-") for name in names)


async def test_validation_bounds_and_error_codes(
    client: AsyncClient, tree: Tree
) -> None:
    owner = headers_for(tree.owner)

    # No term and no filter: refuse rather than list the whole drive.
    for params in ({}, {"q": ""}, {"q": "   "}):
        resp = await client.get("/search", headers=owner, params=params)
        assert resp.status_code == 422, params
        assert resp.json()["error"]["code"] == "empty_query"

    for bad in ({"limit": 0}, {"limit": 101}):
        resp = await client.get("/search", headers=owner, params={"q": "x", **bad})
        assert resp.status_code == 422, bad

    bad_cursor = await client.get(
        "/search", headers=owner, params={"q": "x", "cursor": "not-a-cursor"}
    )
    assert bad_cursor.status_code == 422
    assert bad_cursor.json()["error"]["code"] == "bad_cursor"

    too_long = await client.get("/search", headers=owner, params={"q": "x" * 201})
    assert too_long.status_code == 422

    # A UUID-shaped label that exists nowhere is a 404 (resource filter).
    ghost = await client.get("/search", headers=owner, params={"label": str(uuid.uuid4())})
    assert ghost.status_code == 404


async def test_response_is_a_pointer_not_a_download(
    client: AsyncClient, db: AsyncSession, tree: Tree
) -> None:
    file = await seed_file(db, tree.owner.id, tree.target.id, "photo.png", FileKind.IMAGE)
    await commit(db)
    owner = headers_for(tree.owner)

    body = (await client.get("/search", headers=owner, params={"q": "photo"})).json()
    item = body["items"][0]
    assert set(item) == {
        "id",
        "name",
        "kind",
        "mime_type",
        "size_bytes",
        "folder_id",
        "created_at",
        "rank",
    }
    assert item["id"] == str(file.id)
    assert item["folder_id"] == str(tree.target.id)
    assert "url" not in item and "url_expires_in" not in item
    assert "next_cursor" in body
