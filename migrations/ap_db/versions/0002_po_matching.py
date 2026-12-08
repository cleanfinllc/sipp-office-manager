"""V2 AP extensions (ap_db): po_register, po_match, payment_runs.

Revision ID: 0002_po_matching
Revises: 0001_ap_baseline
Create Date: 2026-06-09

Adds three-way match infrastructure: PO register → PO-to-invoice match →
payment run batching. Fully supports the E2 AP workflow (PO creation, matching,
approval). payment_runs tracks batch ACH / check runs; actual QBO write-back
is a future integration.
"""
from __future__ import annotations

revision = "0002_po_matching"
down_revision = "0001_ap_baseline"
branch_labels = None
depends_on = None

from alembic import op


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS po_register (
            po_id       SERIAL PRIMARY KEY,
            po_number   TEXT NOT NULL UNIQUE,
            vendor_name TEXT,
            llc_name    TEXT,
            description TEXT,
            amount      DOUBLE PRECISION,
            status      TEXT DEFAULT 'open',
            created_at  TIMESTAMPTZ DEFAULT NOW(),
            updated_at  TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS po_match (
            id               SERIAL PRIMARY KEY,
            po_id            INTEGER NOT NULL REFERENCES po_register(po_id),
            invoice_id       INTEGER NOT NULL REFERENCES invoices(id),
            match_confidence DOUBLE PRECISION,
            amount_matched   DOUBLE PRECISION,
            status           TEXT DEFAULT 'pending',
            matched_at       TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_po_match_po      ON po_match(po_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_po_match_invoice ON po_match(invoice_id)")

    op.execute("""
        CREATE TABLE IF NOT EXISTS payment_runs (
            id            SERIAL PRIMARY KEY,
            run_date      DATE NOT NULL,
            total_amount  DOUBLE PRECISION,
            invoice_count INTEGER DEFAULT 0,
            status        TEXT DEFAULT 'draft',
            approved_by   TEXT,
            created_at    TIMESTAMPTZ DEFAULT NOW()
        )
    """)


def downgrade() -> None:
    for t in ["payment_runs", "po_match", "po_register"]:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
