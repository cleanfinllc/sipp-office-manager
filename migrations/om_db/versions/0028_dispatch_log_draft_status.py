"""dispatch_log.status — a draft is written down BEFORE it is created.

Revision ID: 0028_dispatch_log_draft_status
Revises: 0027_telemetry_unknown_vs_zero

``core/db_items.create_draft_once`` commits a ``draft_pending`` row, creates
the mail draft, then marks the row ``draft_created``. A crash between the draft
and the second commit used to leave a Gmail draft nobody had a record of, and
the next run created another. A pending row with no draft id is now the
detectable trace of that window. Legacy rows keep ``status`` NULL (complete).

Additive and idempotent, mirrored verbatim in db/schema_postgres.sql.

NOTE for the integrator: 0026/0027 belong to other workstreams; re-point
``down_revision`` when the branches merge.
"""
from alembic import op

revision = "0028_dispatch_log_draft_status"
down_revision = "0027_telemetry_unknown_vs_zero"
branch_labels = None
depends_on = None

_SQL = """
ALTER TABLE dispatch_log ADD COLUMN IF NOT EXISTS status TEXT;
CREATE INDEX IF NOT EXISTS ix_dispatch_log_pending
    ON dispatch_log(incident_id, action) WHERE status = 'draft_pending';
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_dispatch_log_pending;")
    op.execute("ALTER TABLE dispatch_log DROP COLUMN IF EXISTS status;")
