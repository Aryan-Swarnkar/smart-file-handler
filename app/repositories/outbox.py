"""Outbox writes — the ONLY bridge from DB state to Celery.

The API inserts rows in the SAME transaction as the state change they
announce; the relay (Phase 6) claims unpublished rows with
SELECT ... FOR UPDATE SKIP LOCKED and publishes them. At-least-once
delivery: consumers must be idempotent.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, NamedTuple, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tracing import outbox_traceparent
from app.db.models import Outbox


class OutboxClaim(NamedTuple):
    """One row handed to the relay. `attempts` is the post-increment value
    (the count of claim cycles this row has survived)."""

    id: int
    event_type: str
    payload: dict[str, Any]
    attempts: int


class OutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def insert_event(
        self, *, event_type: str, payload: dict[str, Any]
    ) -> Outbox:
        """Flush (no commit) — the caller's transaction makes the state
        change and its announcement atomic.

        The current trace context rides in the payload (Phase 11): the relay
        extracts it and publishes the task as a child of the same trace, so
        one upload is one trace across API -> outbox -> relay -> worker.
        Nothing is added when tracing is disabled.
        """
        traced = dict(payload)
        traceparent = outbox_traceparent()
        if traceparent is not None:
            traced.setdefault("traceparent", traceparent)
        row = Outbox(event_type=event_type, payload=traced)
        self._session.add(row)
        await self._session.flush()
        return row

    async def unpublished_stats(self) -> tuple[int, float]:
        """(count, age_seconds) of unpublished rows, in ONE statement.

        The relay samples this for ``sfh_outbox_*``; age is 0 when the queue
        is empty. Keeping it here (repositories own SQL) means the metric
        definition is one indexed aggregate on the partial index.
        """
        row = (
            await self._session.execute(
                select(
                    func.count(Outbox.id),
                    func.coalesce(
                        func.extract(
                            "epoch", func.now() - func.min(Outbox.created_at)
                        ),
                        0.0,
                    ),
                ).where(Outbox.published_at.is_(None))
            )
        ).one()
        return int(row[0] or 0), float(row[1] or 0.0)

    async def claim_unpublished(self, *, limit: int) -> list[OutboxClaim]:
        """Claim up to `limit` unpublished rows for THIS relay instance:
        SELECT ... FOR UPDATE SKIP LOCKED, then attempts++ on exactly those
        rows — same transaction, which the CALLER commits before any broker
        I/O (row locks must never span a network call).

        Two relays racing get disjoint sets at that instant; a row that is
        re-claimed later (published_at still NULL — crash between send and
        stamp) is republished: at-least-once, made harmless by idempotent
        tasks. Oldest-first via the partial unpublished index."""
        rows = (
            await self._session.execute(
                select(Outbox.id, Outbox.event_type, Outbox.payload, Outbox.attempts)
                .where(Outbox.published_at.is_(None))
                .order_by(Outbox.created_at.asc(), Outbox.id.asc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        if not rows:
            return []
        await self._session.execute(
            update(Outbox)
            .where(Outbox.id.in_([r.id for r in rows]))
            .values(attempts=Outbox.attempts + 1)
        )
        return [
            OutboxClaim(
                id=r.id, event_type=r.event_type, payload=r.payload, attempts=r.attempts + 1
            )
            for r in rows
        ]

    async def stamp_published(self, ids: Sequence[int]) -> int:
        """Stamp the rows whose send succeeded. `published_at IS NULL` keeps
        the write idempotent (a double stamp can never overwrite)."""
        if not ids:
            return 0
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                update(Outbox)
                .where(Outbox.id.in_(list(ids)), Outbox.published_at.is_(None))
                .values(published_at=func.now())
            ),
        )
        return result.rowcount

    async def has_unpublished_event(
        self,
        *,
        event_type: str,
        file_id: uuid.UUID | None = None,
        folder_id: uuid.UUID | None = None,
    ) -> bool:
        """True while an unpublished event of this type still targets the
        same row — the dedupe used by the sweeper's rescue (file.reprocess)
        and by trash purge requests (file.purge / folder.purge). One target
        key must be supplied; the payload is JSONB, so the comparison casts
        the extracted text."""
        if (file_id is None) == (folder_id is None):
            raise ValueError("exactly one of file_id / folder_id is required")
        key = "file_id" if file_id is not None else "folder_id"
        target = file_id if file_id is not None else folder_id
        stmt = (
            select(Outbox.id)
            .where(
                Outbox.event_type == event_type,
                Outbox.published_at.is_(None),
                Outbox.payload[key].astext == str(target),
            )
            .limit(1)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def delete_unpublished(
        self,
        *,
        event_type: str,
        file_id: uuid.UUID | None = None,
        folder_id: uuid.UUID | None = None,
    ) -> int:
        """Drop queued work for a target that no longer needs it.

        Restore uses this to CANCEL a purge request that has not reached the
        broker yet: the user asked for deletion and then undid it, so the
        safest outcome is that the job never runs. A request the relay has
        already claimed cannot be recalled — the worker's conditional
        `deleted_at IS NOT NULL` check is the second line of defense there.
        """
        if (file_id is None) == (folder_id is None):
            raise ValueError("exactly one of file_id / folder_id is required")
        key = "file_id" if file_id is not None else "folder_id"
        target = file_id if file_id is not None else folder_id
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                delete(Outbox).where(
                    Outbox.event_type == event_type,
                    Outbox.published_at.is_(None),
                    Outbox.payload[key].astext == str(target),
                )
            ),
        )
        return int(result.rowcount or 0)
