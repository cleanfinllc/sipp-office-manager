"""inverter_registry: drop the vestigial `last_cf_detail` column.

Revision ID: 0021_drop_last_cf_detail
Revises: 0020_inverter_cf_daily

The column exists on the live local database and in **no** migration and **no**
section of `db/schema_postgres.sql`, so a fresh build — which is what a new
Cloud SQL deployment gets — does not have it. That divergence is the whole
reason to resolve it: local and cloud would otherwise disagree about the shape
of `inverter_registry` with nothing recording why.

Measured 2026-08-12 before dropping:

    rows in inverter_registry        : 143
    rows with last_cf_detail NOT NULL:   0
    references anywhere in the source:   0

Nothing writes it, nothing reads it, and it has never held a value. Unlike
`routing_log.ollama_model` (0011), there is nothing to preserve — that one held
157 rows of real attribution and had to be folded into its canonical column
first. The difference is why each was checked rather than assumed.

`IF EXISTS` so this is a no-op against a database built from the schema file.
"""
from alembic import op

revision = "0021_drop_last_cf_detail"
down_revision = "0020_inverter_cf_daily"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE inverter_registry DROP COLUMN IF EXISTS last_cf_detail")


def downgrade() -> None:
    op.execute("ALTER TABLE inverter_registry ADD COLUMN IF NOT EXISTS last_cf_detail TEXT")
