"""vendor_folder_registry + filing_audit_findings.

Revision ID: 0006_filing_registry_and_audit
Revises: 0005_intake_dedup_and_iso_dates

* ``vendor_folder_registry`` — one filing folder per vendor. Step 4 routes a
  registered vendor there before asking Gemini, so a vendor's bills cannot
  scatter across folders.
* ``filing_audit_findings`` — the weekly audit's proposals (step5_audit.py),
  approved or rejected by a person on the dashboard.

Additive-and-idempotent, mirrored in db/schema_postgres.sql.
"""
from alembic import op

revision = "0006_filing_registry_and_audit"
down_revision = "0005_intake_dedup_and_iso_dates"
branch_labels = None
depends_on = None

_SQL = """
CREATE TABLE IF NOT EXISTS vendor_folder_registry (
    vendor_key   TEXT PRIMARY KEY,               -- _common.normalize_vendor_key
    vendor_name  TEXT NOT NULL,
    folder       TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'proposed'
                 CHECK (status IN ('proposed', 'confirmed')),
    source       TEXT NOT NULL,                  -- 'filing' | 'audit' | 'human'
    decided_by   TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Weekly filing audit (step5_audit.py). Findings are PROPOSALS: nothing is
-- moved, restored or registered until a person approves one on the dashboard.
-- A rejected fingerprint is never raised again; an open finding the next run
-- no longer sees becomes 'resolved'.
CREATE TABLE IF NOT EXISTS filing_audit_findings (
    id            SERIAL PRIMARY KEY,
    fingerprint   TEXT NOT NULL UNIQUE,
    kind          TEXT NOT NULL,   -- unrouted | vendor_split | entity_folder | new_vendor | dismissed_bill | review_bill
    vendor_key    TEXT,
    invoice_ids   INTEGER[] NOT NULL DEFAULT '{}',
    summary       TEXT NOT NULL,
    proposal      JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence      JSONB NOT NULL DEFAULT '{}'::jsonb,
    status        TEXT NOT NULL DEFAULT 'open'
                  CHECK (status IN ('open', 'approved', 'rejected', 'cleared', 'resolved', 'failed')),
    decided_by    TEXT,
    decided_at    TIMESTAMPTZ,
    decision_note TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_filing_audit_status ON filing_audit_findings(status);
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS filing_audit_findings;"
               "DROP TABLE IF EXISTS vendor_folder_registry;")
