"""incident_evidence — vendor correspondence matched to a ticket.

Revision ID: 0025_incident_evidence
Revises: 0024_feed_discrepancy_site_level

The O&M pipeline followed only the threads it had itself drafted, and the
vendor-report scan kept one question ("is this a NEW site issue?") and
discarded everything else. Pine Hollow's wasp remediation was performed
(service report 2026-08-04, follow-up 08-11), invoiced (#2500417) and paid
(09-03) in the operator's own threads with Acme Pest while nine tickets
stayed DISPATCHED with "no vendor reply". This table holds the message that
proves a ticket's state, one row per (ticket, message), and is the idempotency
key for 7-vendor-correspondence.py.

Additive-and-idempotent, mirrored verbatim in db/schema_postgres.sql.
"""
from alembic import op

revision = "0025_incident_evidence"
down_revision = "0024_feed_discrepancy_site_level"
branch_labels = None
depends_on = None

_SQL = """
CREATE TABLE IF NOT EXISTS incident_evidence (
    evidence_id     SERIAL PRIMARY KEY,
    incident_id     INTEGER NOT NULL REFERENCES incident_tracker(incident_id),
    message_id      TEXT NOT NULL,
    thread_id       TEXT,
    kind            TEXT NOT NULL,
    vendor_id       INTEGER REFERENCES vendor_contacts(vendor_id),
    sender          TEXT,
    subject         TEXT,
    message_date    TIMESTAMPTZ,
    service_date    DATE,
    invoice_number  TEXT,
    amount_usd      DOUBLE PRECISION,
    summary         TEXT,
    confidence      DOUBLE PRECISION,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (incident_id, message_id)
);
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS incident_evidence;")
