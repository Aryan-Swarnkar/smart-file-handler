"""Append-only audit_log writer.

Rows: login, share/link create/revoke, delete/purge, restore. Append-only by
construction - no update or delete code path exists anywhere for audit rows.
Phase 8+.
May depend on: repositories.audit_log.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.audit_log import AuditLogRepository


class AuditService:
    """Thin writer around AuditLogRepository.

    Deliberately does NOT commit: callers record inside the same transaction
    as the state change they are auditing, so a rolled-back change can never
    leave an audit row behind (and vice versa).
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = AuditLogRepository(session)

    async def record(
        self,
        actor_id: uuid.UUID | None,
        action: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        await self._repo.insert(
            actor_id=actor_id, action=action, details=details or {}
        )
