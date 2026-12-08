"""qbo_payee_types: (payee, expense account) -> O&M cost type, classified once.

Revision ID: 0033_qbo_payee_types
Revises: 0032_drop_unused_snapshot_table

The QBO cost fetch knew only the vendors named in om-config vendor_type_map, so
a vendor nobody mapped was invisible however much the books paid it. Each
(payee, account) pair is now screened once by the LLM and the verdict stored
here; a person's verdict (decided_by='human') outranks the model's.
Additive-and-idempotent, mirrored in db/schema_postgres.sql.
"""
from alembic import op

revision = "0033_qbo_payee_types"
down_revision = "0032_drop_unused_snapshot_table"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS qbo_payee_types (
    payee_type_id SERIAL PRIMARY KEY,
    vendor        TEXT NOT NULL,
    account       TEXT NOT NULL,
    cost_type     TEXT NOT NULL,
    confidence    DOUBLE PRECISION,
    reason        TEXT,
    decided_by    TEXT NOT NULL DEFAULT 'llm',
    status        TEXT NOT NULL DEFAULT 'review',
    prompt_hash   TEXT,
    created_at    TIMESTAMPTZ DEFAULT now(),
    updated_at    TIMESTAMPTZ DEFAULT now(),
    UNIQUE (vendor, account)
);
""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS qbo_payee_types;")
