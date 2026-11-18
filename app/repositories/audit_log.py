"""Audit log queries.

Append-only: INSERT only - no update or delete path exists for audit rows
(the audit_service is the sole writer). Model lands in Phase 2; writers in
Phase 8+.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog


class AuditLogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def insert(
        self,
        *,
        actor_id: uuid.UUID | None,
        action: str,
        details: dict[str, Any],
    ) -> AuditLog:
        """Append one row (flush, not commit — the CALLER owns the
        transaction, which is what makes "audit row and state change commit
        together" true by construction)."""
        entry = AuditLog(actor_id=actor_id, action=action, details=details)
        self._session.add(entry)
        await self._session.flush()
        return entry
