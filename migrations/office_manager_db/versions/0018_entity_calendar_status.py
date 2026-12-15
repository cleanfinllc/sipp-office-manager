"""entity_calendar_events.status — supersede, never delete.

Revision ID: 0018_entity_calendar_status
Revises: 0017_cash_balances_as_of_date

The event id used to hash date + title + entity, so a due date that moved
created a new row and stranded the old one open: it alarmed forever. Rows are
now keyed on InCorp's item id and an open row absent from a complete fetch is
marked ``superseded`` (kept, with its reminder history, out of every reminder
and dashboard query). Additive and idempotent; mirrored in
db/schema_postgres.sql.
"""
from alembic import op

revision = "0018_entity_calendar_status"
down_revision = "0017_cash_balances_as_of_date"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE entity_calendar_events "
        "ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active';"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE entity_calendar_events DROP COLUMN IF EXISTS status;")
