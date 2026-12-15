"""invoice_history QBO key + status, invoice_scan_log, invoice_issues.

Revision ID: 0026_invoice_history_qbo_key
Revises: 0025_incident_evidence

WS6 of the agent hardening plan. QBO dedup matched ``notes LIKE '%qbo:12%'``,
so transaction 12 also matched 123 and 1234 and rows flipped amounts every run.
``qbo_txn_id`` + ``qbo_line_key`` give an exact key (unique index). The id is
back-filled from ``notes``; any pre-existing duplicate group is neutralised by
re-keying the later rows (never deleted) so the index can be built.
``status`` lets a QBO row that vanished from QuickBooks be voided without a
DELETE. ``invoice_scan_log`` makes each PDF extract once; ``invoice_issues`` is
the review queue the weekly report reads.

Additive-and-idempotent, mirrored in db/schema_postgres.sql.

NOTE for the integrator: down_revision is the om_db head on the WS6 branch; when
branches merge, re-point it behind whichever om_db migration landed first.
"""
from alembic import op

revision = "0026_invoice_history_qbo_key"
down_revision = "0025_incident_evidence"
branch_labels = None
depends_on = None

_SQL = """
ALTER TABLE invoice_history ADD COLUMN IF NOT EXISTS qbo_txn_id TEXT;
ALTER TABLE invoice_history ADD COLUMN IF NOT EXISTS qbo_line_key TEXT NOT NULL DEFAULT '';
ALTER TABLE invoice_history ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active';

UPDATE invoice_history
   SET qbo_txn_id = substring(notes from 'qbo:([A-Za-z0-9_-]+)')
 WHERE source = 'qbo' AND qbo_txn_id IS NULL AND notes ~ 'qbo:[A-Za-z0-9_-]+';

UPDATE invoice_history h
   SET qbo_line_key = 'dup-' || h.invoice_id::text
  FROM (SELECT invoice_id,
               row_number() OVER (PARTITION BY qbo_txn_id, project_co, cost_type, qbo_line_key
                                  ORDER BY invoice_id) AS rn
          FROM invoice_history WHERE qbo_txn_id IS NOT NULL) d
 WHERE d.invoice_id = h.invoice_id AND d.rn > 1;

CREATE UNIQUE INDEX IF NOT EXISTS ux_invoice_history_qbo
    ON invoice_history (qbo_txn_id, project_co, cost_type, qbo_line_key)
    WHERE qbo_txn_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS invoice_scan_log (
    scan_id         SERIAL PRIMARY KEY,
    file_key        TEXT NOT NULL UNIQUE,
    content_sha256  TEXT,
    vendor_name     TEXT,
    outcome         TEXT NOT NULL,
    invoice_id      INTEGER REFERENCES invoice_history(invoice_id),
    detail          TEXT,
    scanned_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_invoice_scan_log_sha ON invoice_scan_log (content_sha256);

CREATE TABLE IF NOT EXISTS invoice_issues (
    issue_id        SERIAL PRIMARY KEY,
    file_key        TEXT NOT NULL UNIQUE,
    folder          TEXT,
    filename        TEXT,
    project         TEXT,
    project_co      TEXT,
    vendor_name     TEXT,
    invoice_date    TEXT,
    amount_usd      DOUBLE PRECISION,
    cost_type       TEXT,
    issue_types     TEXT NOT NULL,
    action          TEXT,
    llm_suggestion  TEXT,
    status          TEXT NOT NULL DEFAULT 'open',
    first_seen      TIMESTAMPTZ DEFAULT NOW(),
    last_seen       TIMESTAMPTZ DEFAULT NOW(),
    resolved_at     TIMESTAMPTZ
);
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute(
        "DROP TABLE IF EXISTS invoice_issues;"
        "DROP TABLE IF EXISTS invoice_scan_log;"
        "DROP INDEX IF EXISTS ux_invoice_history_qbo;"
        "ALTER TABLE invoice_history DROP COLUMN IF EXISTS status;"
        "ALTER TABLE invoice_history DROP COLUMN IF EXISTS qbo_line_key;"
        "ALTER TABLE invoice_history DROP COLUMN IF EXISTS qbo_txn_id;"
    )
