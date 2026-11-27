"""Bulk-seed the load-test database (Phase 12).

COPY, not INSERT: presets are sized so that a row-by-row seed would take
longer than the load test itself.

    S   1 000 users    10 000 files    (~1 min)
    M  10 000 users   100 000 files    (~5 min)
    L  50 000 users 1 000 000 files    (~40 min, needs ~3 GB free)

Everything is written to a DEDICATED database (`..._load`) so the dev stack
and its data are untouched. `--reset` drops/recreates only databases whose
name ends in `_load` - a guard rail, not a suggestion.

The script prints table/index sizes at the end (spec requirement) and writes
a manifest with the credentials, ids and public-link tokens the locust
personas need. The manifest is gitignored: it contains a (throwaway) argon2
hash and live link tokens.

Run:
    uv run python loadtest/seed.py --preset s --reset
    uv run python loadtest/seed.py --preset m       # add to an existing seed
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
from argon2 import PasswordHasher

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_DIR = Path(__file__).resolve().parent

# One password for every seeded account. Hashing 50k passwords at argon2's
# ~100 ms would cost 1.5 hours and prove nothing: these accounts are throwaway
# and exist only for the duration of a load run.
LOAD_PASSWORD = "load-test-password"

PRESETS: dict[str, dict[str, int]] = {
    # users, files_per_user, subfolders_per_user
    "s": {"users": 1_000, "files_per_user": 10, "subfolders": 3},
    "m": {"users": 10_000, "files_per_user": 10, "subfolders": 3},
    "l": {"users": 50_000, "files_per_user": 20, "subfolders": 3},
}

# How many fully-detailed users go into the manifest (locust needs real ids;
# the Browser persona never needs more distinct accounts than its peak user
# count, and 1 200 covers a 1 000-user run with headroom).
MANIFEST_USERS = 1_200
DEEP_CHAIN_USERS = 8
DEEP_DEPTHS = (1, 5, 10, 20)

MIME_KINDS = (
    ("image/jpeg", "image", "jpg", 15),
    ("application/pdf", "pdf", "pdf", 30),
    ("text/plain", "other", "txt", 35),
    ("text/csv", "other", "csv", 20),
)
TOPICS = ("finance", "legal", "research", "ops", "design")
THINGS = ("invoice", "contract", "dashboard", "screenshot", "dataset")
NAME_STEMS = (
    "quarterly-report",
    "night-ledger",
    "design-brief",
    "meeting-notes",
    "scan",
    "budget",
    "roadmap",
    "receipt",
    "photo",
    "export",
)

COPY_CHUNK = 10_000


def _dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


def _default_url() -> str:
    return os.environ.get(
        "LOAD_DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/smart_file_handler_load",
    )


def _db_parts(url: str) -> tuple[str, str]:
    """(maintenance_dsn, database_name) from a full DSN."""
    dsn = _dsn(url)
    db_name = dsn.rsplit("/", 1)[1].split("?", 1)[0]
    return dsn.rsplit("/", 1)[0] + "/postgres", db_name


async def _reset_database(url: str) -> None:
    admin_dsn, db_name = _db_parts(url)
    if not db_name.endswith("_load"):
        raise SystemExit(
            f"refusing to drop {db_name!r}: --reset only touches databases whose "
            "name ends in '_load'"
        )
    conn = await asyncpg.connect(admin_dsn)
    try:
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            db_name,
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()
    print(f"reset: dropped and recreated {db_name}")


def _run_migrations(url: str) -> None:
    # alembic/env.py builds an ASYNC engine: it needs the +asyncpg driver.
    env = dict(os.environ, DATABASE_URL=url, PYTHONUNBUFFERED="1")
    print("reset: alembic upgrade head")
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env=env,
        check=True,
    )


def _check_disk(preset: str) -> None:
    if preset != "l":
        return
    free = shutil.disk_usage(REPO_ROOT).free
    # 1M file rows with generated tsvector + trigram index measured at ~1.1 GB
    # in the M run; 3 GB leaves room for WAL, autovacuum and the cluster's
    # existing data.
    need = 3 * 1024**3
    if free < need:
        raise SystemExit(
            f"preset L needs ~{need / 1024**3:.0f} GB free, found "
            f"{free / 1024**3:.1f} GB - refusing to start"
        )


def _file_row(
    *,
    file_id: uuid.UUID,
    user_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    rng: random.Random,
    now: datetime,
) -> tuple[Any, ...]:
    mime, kind, ext, _ = rng.choices(
        MIME_KINDS, weights=[k[3] for k in MIME_KINDS], k=1
    )[0]
    stem = rng.choice(NAME_STEMS)
    created = now - timedelta(
        days=rng.randint(0, 364), seconds=rng.randint(0, 86_399)
    )
    size = rng.randint(2_048, 4_000_000)
    topic = rng.choice(TOPICS) if kind == "pdf" else None
    text = (
        f"{stem} {topic or 'general'} document {file_id.hex[:8]} for the "
        f"load test corpus; reviewed by the ops team."
    )
    return (
        file_id,
        user_id,
        folder_id,
        f"{stem}-{file_id.hex[:8]}.{ext}",
        mime,
        size,
        hashlib.sha256(file_id.bytes).hexdigest(),
        f"load/{file_id.hex}",
        "done",
        kind,
        None,  # error
        topic,
        text,
        None,  # deleted_at
        created,
        None,  # upload_expires_at
    )


async def _copy(
    conn: asyncpg.Connection, table: str, columns: list[str], rows: list[tuple[Any, ...]]
) -> None:
    for start in range(0, len(rows), COPY_CHUNK):
        await conn.copy_records_to_table(
            table, records=rows[start : start + COPY_CHUNK], columns=columns
        )
    rows.clear()


async def _insert_many(
    conn: asyncpg.Connection, sql: str, rows: list[tuple[Any, ...]]
) -> None:
    """Parameterised batch insert for tables COPY cannot encode.

    `users.email` is citext, and asyncpg's COPY is binary-only: it has no
    binary encoder for citext. Parameter binding sends it as text and Postgres
    casts, so users go through executemany while every other table uses COPY.
    """
    for start in range(0, len(rows), COPY_CHUNK):
        await conn.executemany(sql, rows[start : start + COPY_CHUNK])
    rows.clear()


async def seed(url: str, preset: str, tag: str, manifest_users: int) -> dict[str, Any]:
    cfg = PRESETS[preset]
    rng = random.Random(cfg["users"] * 7 + cfg["files_per_user"])
    now = datetime.now(UTC)
    password_hash = PasswordHasher().hash(LOAD_PASSWORD)

    conn = await asyncpg.connect(_dsn(url))
    await conn.execute("SET synchronous_commit = off")
    counts: dict[str, int] = {}
    manifest_users_out: list[dict[str, Any]] = []
    deep_users: list[dict[str, Any]] = []
    links: list[dict[str, str]] = []
    started = time.perf_counter()

    try:
        # --- users -----------------------------------------------------------
        user_rows: list[tuple[Any, ...]] = []
        user_ids: list[uuid.UUID] = []
        emails: list[str] = []
        for i in range(cfg["users"]):
            uid = uuid.uuid4()
            email = f"lt{tag}-{i:06d}@loadtest.example"
            user_ids.append(uid)
            emails.append(email)
            user_rows.append((uid, email, password_hash))
        await _insert_many(
            conn,
            "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, $3)",
            user_rows,
        )
        counts["users"] = cfg["users"]
        print(f"users        {cfg['users']:>9,}")

        # --- folders ---------------------------------------------------------
        folder_rows: list[tuple[Any, ...]] = []
        folder_ids_by_user: list[dict[str, Any]] = []
        for uid in user_ids:
            root = uuid.uuid4()
            subs = [uuid.uuid4() for _ in range(cfg["subfolders"])]
            folder_ids_by_user.append({"root": root, "subfolders": subs})
            created = now - timedelta(days=rng.randint(0, 364))
            folder_rows.append((root, uid, None, "My Files", None, created))
            for n, sub in enumerate(subs):
                folder_rows.append(
                    (sub, uid, root, f"folder-{n + 1}", None, created)
                )
        await _copy(
            conn,
            "folders",
            ["id", "owner_id", "parent_id", "name", "deleted_at", "created_at"],
            folder_rows,
        )
        counts["folders"] = cfg["users"] * (1 + cfg["subfolders"])
        print(f"folders      {counts['folders']:>9,}")

        # --- files -----------------------------------------------------------
        file_rows: list[tuple[Any, ...]] = []
        file_ids_by_user: list[list[uuid.UUID]] = []
        total_files = cfg["users"] * cfg["files_per_user"]
        for idx, uid in enumerate(user_ids):
            tree = folder_ids_by_user[idx]
            mine: list[uuid.UUID] = []
            for _ in range(cfg["files_per_user"]):
                fid = uuid.uuid4()
                mine.append(fid)
                folder = rng.choice([tree["root"], *tree["subfolders"]])
                file_rows.append(
                    _file_row(
                        file_id=fid, user_id=uid, folder_id=folder, rng=rng, now=now
                    )
                )
            file_ids_by_user.append(mine)
            if len(file_rows) >= COPY_CHUNK:
                await _copy(conn, "files", FILE_COLUMNS, file_rows)
        await _copy(conn, "files", FILE_COLUMNS, file_rows)
        counts["files"] = total_files
        print(f"files        {total_files:>9,}")

        # --- labels + file_labels (30% of files carry one) -------------------
        label_rows: list[tuple[Any, ...]] = []
        file_label_rows: list[tuple[Any, ...]] = []
        for idx, uid in enumerate(user_ids):
            topic = uuid.uuid4()
            thing = uuid.uuid4()
            label_rows.append((topic, uid, rng.choice(TOPICS), "doc_topic"))
            label_rows.append((thing, uid, rng.choice(THINGS), "thing"))
            if idx < manifest_users:
                for fid in file_ids_by_user[idx]:
                    if rng.random() < 0.3:
                        chosen = topic if rng.random() < 0.6 else thing
                        file_label_rows.append(
                            (fid, chosen, round(rng.uniform(0.55, 0.99), 3))
                        )
        await _copy(conn, "labels", ["id", "user_id", "name", "kind"], label_rows)
        await _copy(
            conn, "file_labels", ["file_id", "label_id", "confidence"], file_label_rows
        )
        counts["labels"] = len(user_ids) * 2
        print(f"labels       {counts['labels']:>9,}")

        # --- permissions: every user shares one folder with a neighbour ------
        perm_rows: list[tuple[Any, ...]] = []
        for idx, uid in enumerate(user_ids):
            target_idx = (idx * 7 + 1) % len(user_ids)
            if target_idx == idx:
                continue
            perm_rows.append(
                (
                    uuid.uuid4(),
                    uid,  # grantee
                    user_ids[target_idx],  # granted_by (the owner)
                    "viewer" if idx % 3 else "editor",
                    None,
                    folder_ids_by_user[target_idx]["subfolders"][0],
                )
            )
        await _copy(
            conn,
            "permissions",
            ["id", "grantee_id", "granted_by_id", "role", "file_id", "folder_id"],
            perm_rows,
        )
        counts["permissions"] = cfg["users"] - 1
        print(f"permissions  {counts['permissions']:>9,}")

        # --- public links (anonymous-access persona) -------------------------
        for idx in range(0, len(user_ids), max(1, cfg["users"] // 200)):
            owner = user_ids[idx]
            fid = file_ids_by_user[idx][0]
            token = f"lt{tag}{idx:06d}" + secrets_token()
            links.append({"token": token, "type": "file"})
            await conn.execute(
                "INSERT INTO share_links (id, created_by_id, token_hash, file_id, "
                "allow_download) VALUES ($1, $2, $3, $4, true)",
                uuid.uuid4(),
                owner,
                hashlib.sha256(token.encode()).hexdigest(),
                fid,
            )
        counts["share_links"] = len(links)
        print(f"share_links  {counts['share_links']:>9,}")

        # --- deep chains for the access-check benchmark ----------------------
        # Owner has a 20-level chain; a SEPARATE viewer is granted `viewer` on
        # level 1, so every read at depth D makes the access check walk the
        # full ancestor path (an inherited grant, not the owner's short path).
        for n, uid in enumerate(user_ids[:DEEP_CHAIN_USERS]):
            viewer = user_ids[(n + 101) % len(user_ids)]
            parent = folder_ids_by_user[n]["root"]
            chain: dict[int, uuid.UUID] = {}
            for depth in range(1, max(DEEP_DEPTHS) + 1):
                node = uuid.uuid4()
                await conn.execute(
                    "INSERT INTO folders (id, owner_id, parent_id, name) "
                    "VALUES ($1, $2, $3, $4)",
                    node,
                    uid,
                    parent,
                    f"depth-{depth}",
                )
                parent = node
                if depth in DEEP_DEPTHS:
                    chain[depth] = node
            await conn.execute(
                "INSERT INTO permissions (id, grantee_id, granted_by_id, role, folder_id) "
                "VALUES ($1, $2, $3, 'viewer', $4)",
                uuid.uuid4(),
                viewer,
                uid,
                chain[1],
            )
            deep_users.append(
                {
                    "viewer_email": emails[(n + 101) % len(user_ids)],
                    "owner_email": emails[n],
                    "depths": {str(d): str(fid) for d, fid in chain.items()},
                }
            )
        counts["folders"] += DEEP_CHAIN_USERS * max(DEEP_DEPTHS)

        # --- manifest --------------------------------------------------------
        for idx in range(min(manifest_users, cfg["users"])):
            manifest_users_out.append(
                {
                    "email": emails[idx],
                    "root": str(folder_ids_by_user[idx]["root"]),
                    "folders": [str(f) for f in folder_ids_by_user[idx]["subfolders"]],
                    "files": [str(f) for f in file_ids_by_user[idx]],
                }
            )
    finally:
        await conn.close()

    elapsed = time.perf_counter() - started
    manifest = {
        "preset": preset,
        "tag": tag,
        "password": LOAD_PASSWORD,
        "created_at": now.isoformat(),
        "users": manifest_users_out,
        "deep": deep_users,
        "links": links,
        "counts": counts,
    }
    path = MANIFEST_DIR / f".seed-{preset}.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    print(f"\nseeded {preset} in {elapsed / 60:.1f} min -> {path.name}")
    return manifest


def secrets_token() -> str:
    return uuid.uuid4().hex[:24]


async def _sizes(url: str) -> None:
    conn = await asyncpg.connect(_dsn(url))
    try:
        print("\ntable sizes (live rows, total = heap + indexes + toast):")
        rows = await conn.fetch(
            "SELECT relname, n_live_tup, pg_size_pretty(pg_total_relation_size(relid)) AS total,"
            " pg_size_pretty(pg_indexes_size(relid)) AS indexes"
            " FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 12"
        )
        for row in rows:
            print(
                f"  {row['relname']:<18} {row['n_live_tup']:>9,} rows  "
                f"{row['total']:>9}  (indexes {row['indexes']})"
            )
        total = await conn.fetchval(
            "SELECT pg_size_pretty(pg_database_size(current_database()))"
        )
        print(f"  database total: {total}")
    finally:
        await conn.close()


FILE_COLUMNS = [
    "id",
    "user_id",
    "folder_id",
    "original_name",
    "mime_type",
    "size_bytes",
    "sha256",
    "storage_key",
    "status",
    "kind",
    "error",
    "doc_topic",
    "extracted_text",
    "deleted_at",
    "created_at",
    "upload_expires_at",
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preset", choices=sorted(PRESETS), default="s")
    parser.add_argument("--url", default=_default_url())
    parser.add_argument(
        "--reset",
        action="store_true",
        help="drop + recreate the *_load database, then run alembic upgrade head",
    )
    parser.add_argument("--tag", default="")
    parser.add_argument("--manifest-users", type=int, default=MANIFEST_USERS)
    args = parser.parse_args()

    tag = args.tag or args.preset
    _check_disk(args.preset)
    if args.reset:
        asyncio.run(_reset_database(args.url))
        _run_migrations(args.url)
    asyncio.run(seed(args.url, args.preset, tag, args.manifest_users))
    asyncio.run(_sizes(args.url))


if __name__ == "__main__":
    main()
