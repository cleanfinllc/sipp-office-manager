"""invoices.historical + paid_at — settled invoices ingested for the record.

Revision ID: 0004_historical_paid
Revises: 0003_rename_project_co

Vendor invoices that arrived through an internal Google Group never carried
the AP intake label, so ap_db never saw them (Acme Pest ×3, Bright Line
Electric, Ridgeline, Lakeside USD 12 ... found 2026-11-09 by the O&M
vendor-correspondence scan). They were paid by hand months ago. Ingesting
them through the normal flow would queue seven-month-old settled bills for
approval, so step1 flags rows older than `--historical-paid-days` as
`historical` and step2 lands them as status `paid` (new terminal status)
with `paid_at`, after parsing so the record is complete.

Additive-and-idempotent, mirrored verbatim in db/schema_postgres.sql.
"""
from alembic import op

revision = "0004_historical_paid"
down_revision = "0003_rename_project_co"
branch_labels = None
depends_on = None

_SQL = """
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS historical BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS paid_at TEXT;
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute("ALTER TABLE invoices DROP COLUMN IF EXISTS paid_at;"
               "ALTER TABLE invoices DROP COLUMN IF EXISTS historical;")
