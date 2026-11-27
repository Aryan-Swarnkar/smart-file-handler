"""Enable pg_stat_statements for query-level observability (Phase 11).

Revision ID: 20261120_pg_stat_statements
Revises: 20261117_upload_pending

The extension and its shared-memory hooks are two separate things:

- ``shared_preload_libraries=pg_stat_statements`` is a POSTMASTER setting and
  lives in docker-compose's postgres command (and in any managed DB's
  parameter group). Changing it needs a restart; this migration cannot do it.
- ``CREATE EXTENSION`` registers the views/functions and only succeeds when
  the library is already preloaded.

Operator note: in production the app's DB role is normally NOT superuser, so
the extension must be created once by the database owner before this migration
runs (``CREATE EXTENSION pg_stat_statements;`` as the owner). ``IF NOT EXISTS``
makes that pre-creation a no-op here instead of a hard failure.
"""

from __future__ import annotations

from alembic import op

revision: str = "20261120_pg_stat_statements"
down_revision: str | None = "20261117_upload_pending"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")


def downgrade() -> None:
    op.execute("DROP EXTENSION IF EXISTS pg_stat_statements")
