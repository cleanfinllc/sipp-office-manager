"""cash_balances.as_of_date — the date a balance was read (WS11 item 5).

Revision ID: 0017_cash_balances_as_of_date
Revises: 0016_dashboard_usage

Cash management runs on the 25th and labels rows with the NEXT month, so the
DSCR monitor's ``bank_delta`` CFADS for October read the change between 25
August and 25 September. ``as_of_date`` records when the balance was read.

Existing rows are backfilled from ``fetched_at`` (the instant of the read; a
re-run overwrites it with the re-read time, which is still the true as-of).
"""
from alembic import op

revision = "0017_cash_balances_as_of_date"
down_revision = "0016_dashboard_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE cash_balances ADD COLUMN IF NOT EXISTS as_of_date DATE;")
    op.execute("UPDATE cash_balances SET as_of_date = fetched_at::date "
               "WHERE as_of_date IS NULL AND fetched_at IS NOT NULL;")


def downgrade() -> None:
    op.execute("ALTER TABLE cash_balances DROP COLUMN IF EXISTS as_of_date;")
