"""Baseline schema for ap_db — all tables as of 2026-06-08.

Revision ID: 0001_ap_baseline
Revises:
Create Date: 2026-06-08

All statements use CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS
so this is fully idempotent on existing databases.
"""
from __future__ import annotations

from alembic import op

revision = "0001_ap_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS ap_schema_version (
            version      INTEGER NOT NULL,
            applied_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS invoices (
            id                   SERIAL PRIMARY KEY,
            gmail_message_id     TEXT NOT NULL,
            gmail_thread_id      TEXT,
            email_sender         TEXT,
            email_subject        TEXT,
            email_received_at    TEXT,
            attachment_filename  TEXT,
            attachment_mime      TEXT,
            inbox_path           TEXT,
            filed_path           TEXT,
            vendor_name          TEXT,
            invoice_number       TEXT,
            invoice_date         TEXT,
            due_date             TEXT,
            amount_due           DOUBLE PRECISION,
            currency             TEXT DEFAULT 'USD',
            billed_to_llc        TEXT,
            description          TEXT,
            vendor_folder        TEXT,
            vendor_match_score   DOUBLE PRECISION,
            google_tasklist_id   TEXT,
            google_task_id       TEXT,
            status               TEXT NOT NULL DEFAULT 'fetched',
            classification       TEXT,
            error_message        TEXT,
            fetched_at           TEXT,
            parsed_at            TEXT,
            task_created_at      TEXT,
            filed_at             TEXT,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION invoices_updated_at_fn()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = NOW();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)

    op.execute("""
        DROP TRIGGER IF EXISTS invoices_updated_at ON invoices
    """)

    op.execute("""
        CREATE TRIGGER invoices_updated_at
            AFTER UPDATE ON invoices
            FOR EACH ROW
            EXECUTE FUNCTION invoices_updated_at_fn()
    """)

    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_gmail_msg_attachment
            ON invoices(gmail_message_id, attachment_filename)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(status)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_invoices_gmail_msg ON invoices(gmail_message_id)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_invoices_vendor ON invoices(vendor_name)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_invoices_due_date ON invoices(due_date)
    """)

    # Drop old single-column unique if upgrading from schema v1
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'invoices_gmail_message_id_key'
                  AND conrelid = 'invoices'::regclass
            ) THEN
                ALTER TABLE invoices DROP CONSTRAINT invoices_gmail_message_id_key;
            END IF;
        END $$
    """)

    # Add classification column for pre-existing databases
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'invoices' AND column_name = 'classification'
            ) THEN
                ALTER TABLE invoices ADD COLUMN classification TEXT;
            END IF;
        END $$
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS ap_scan_log (
            id               SERIAL PRIMARY KEY,
            gmail_message_id TEXT NOT NULL,
            processed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            result           TEXT,
            notes            TEXT
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_ap_scan_log_msg ON ap_scan_log(gmail_message_id)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS ap_triage_log (
            id              SERIAL PRIMARY KEY,
            action          TEXT NOT NULL,
            file_path       TEXT,
            dest_path       TEXT,
            old_name        TEXT,
            new_name        TEXT,
            vendor_suggested TEXT,
            confidence      REAL,
            classification  TEXT,
            reason          TEXT,
            performed_by    TEXT DEFAULT 'dashboard',
            created_at      TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_ap_triage_log_action ON ap_triage_log(action)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_ap_triage_log_created ON ap_triage_log(created_at)
    """)

    op.execute("INSERT INTO ap_schema_version (version) VALUES (1) ON CONFLICT DO NOTHING")


def downgrade() -> None:
    pass
