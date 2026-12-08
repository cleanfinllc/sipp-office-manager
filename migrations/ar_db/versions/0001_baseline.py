"""Baseline schema for ar_db — all tables as of 2026-06-08.

Revision ID: 0001_ar_baseline
Revises:
Create Date: 2026-06-08

All statements use CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS
so this is fully idempotent on existing databases.
"""
from __future__ import annotations

from alembic import op

revision = "0001_ar_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS ar_schema_version (
            version INTEGER PRIMARY KEY
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS ppa_invoices (
            id                  SERIAL PRIMARY KEY,
            llc_name            TEXT NOT NULL,
            customer            TEXT NOT NULL,
            invoice_month       INTEGER NOT NULL,
            invoice_year        INTEGER NOT NULL,
            invoice_period_text TEXT,
            total_amount        DOUBLE PRECISION,
            kwh_usage           DOUBLE PRECISION,
            effective_rate      DOUBLE PRECISION,
            pdf_path            TEXT NOT NULL,
            folder_month        TEXT,
            parse_status        TEXT DEFAULT 'ok',
            parse_notes         TEXT,
            scanned_at          TEXT NOT NULL
        )
    """)

    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ix_ppa_invoices_path
            ON ppa_invoices(pdf_path)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS bank_deposits (
            id                  SERIAL PRIMARY KEY,
            entity              TEXT NOT NULL,
            bank                TEXT NOT NULL,
            account_number      TEXT NOT NULL,
            account_role        TEXT,
            txn_date            TEXT,
            txn_month           INTEGER,
            txn_year            INTEGER,
            description         TEXT,
            amount              DOUBLE PRECISION NOT NULL,
            statement_month     INTEGER NOT NULL,
            statement_year      INTEGER NOT NULL,
            pdf_path            TEXT NOT NULL,
            parse_status        TEXT DEFAULT 'ok',
            parse_notes         TEXT,
            scanned_at          TEXT NOT NULL,
            is_noise            INTEGER DEFAULT 0,
            noise_reason        TEXT
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_bank_deposits_entity_period
            ON bank_deposits(entity, txn_year, txn_month)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS ar_matches (
            id                  SERIAL PRIMARY KEY,
            invoice_id          INTEGER NOT NULL REFERENCES ppa_invoices(id),
            deposit_id          INTEGER REFERENCES bank_deposits(id),
            match_status        TEXT NOT NULL,
            match_type          TEXT DEFAULT 'individual',
            match_confidence    DOUBLE PRECISION,
            amount_delta        DOUBLE PRECISION,
            days_to_payment     INTEGER,
            notes               TEXT,
            matched_at          TEXT NOT NULL
        )
    """)

    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ix_ar_matches_invoice
            ON ar_matches(invoice_id)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS deposit_invoice_links (
            id                SERIAL PRIMARY KEY,
            deposit_id        INTEGER NOT NULL REFERENCES bank_deposits(id),
            invoice_id        INTEGER NOT NULL REFERENCES ppa_invoices(id),
            allocation_amount DOUBLE PRECISION,
            match_type        TEXT,
            linked_at         TEXT,
            UNIQUE(deposit_id, invoice_id)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_dil_invoice
            ON deposit_invoice_links(invoice_id)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_dil_deposit
            ON deposit_invoice_links(deposit_id)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS scan_log (
            id          SERIAL PRIMARY KEY,
            scan_type   TEXT NOT NULL,
            pdf_path    TEXT NOT NULL,
            status      TEXT NOT NULL,
            message     TEXT,
            scanned_at  TEXT NOT NULL
        )
    """)

    op.execute("INSERT INTO ar_schema_version (version) VALUES (2) ON CONFLICT DO NOTHING")


def downgrade() -> None:
    pass
