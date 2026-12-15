"""Baseline schema for om_db — all tables as of 2026-06-08.

Revision ID: 0001_om_baseline
Revises:
Create Date: 2026-06-08

All statements use CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS
so this is fully idempotent on existing databases.
"""
from __future__ import annotations

from alembic import op

revision = "0001_om_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS om_schema_version (
            version     INTEGER PRIMARY KEY,
            applied_at  TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS site_registry (
            site_id             SERIAL PRIMARY KEY,
            llc_name            TEXT NOT NULL UNIQUE,
            short_name          TEXT,
            customer            TEXT,
            region              TEXT,
            system_kw_dc        DOUBLE PRECISION,
            ppa_rate_per_kwh    DOUBLE PRECISION DEFAULT 0.0,
            sun_hours_default   DOUBLE PRECISION,
            sun_hours_source    TEXT,
            latitude            DOUBLE PRECISION,
            longitude           DOUBLE PRECISION,
            cluster_id          INTEGER DEFAULT NULL,
            created_at          TIMESTAMPTZ DEFAULT NOW(),
            updated_at          TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS inverter_registry (
            inverter_id         SERIAL PRIMARY KEY,
            site_id             INTEGER NOT NULL REFERENCES site_registry(site_id),
            ae_site_name        TEXT NOT NULL,
            ae_inverter_name    TEXT NOT NULL,
            ae_inverter_full    TEXT,
            model_string        TEXT,
            rated_kw            DOUBLE PRECISION,
            rated_kw_confirmed  INTEGER DEFAULT 0,
            last_cf_pct         DOUBLE PRECISION DEFAULT NULL,
            last_cf_status      TEXT DEFAULT NULL,
            last_cf_date        TEXT DEFAULT NULL,
            site_avg_cf_pct     DOUBLE PRECISION DEFAULT NULL,
            created_at          TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(ae_site_name, ae_inverter_name)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS vendor_contacts (
            vendor_id           SERIAL PRIMARY KEY,
            company_name        TEXT NOT NULL UNIQUE,
            contact_name        TEXT,
            dispatch_email      TEXT,
            phone               TEXT,
            specialty           TEXT,
            notes               TEXT,
            created_at          TIMESTAMPTZ DEFAULT NOW(),
            updated_at          TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS vendor_site_assignments (
            id              SERIAL PRIMARY KEY,
            vendor_id       INTEGER NOT NULL REFERENCES vendor_contacts(vendor_id),
            site_id         INTEGER REFERENCES site_registry(site_id),
            ae_site_name    TEXT,
            primary_vendor  INTEGER DEFAULT 0,
            notes           TEXT,
            UNIQUE(vendor_id, site_id)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS invoice_history (
            invoice_id          SERIAL PRIMARY KEY,
            llc_name            TEXT NOT NULL,
            project_short       TEXT,
            vendor_name         TEXT NOT NULL,
            invoice_num         TEXT,
            invoice_date        TEXT,
            year                INTEGER,
            amount_usd          DOUBLE PRECISION NOT NULL,
            cost_type           TEXT NOT NULL,
            notes               TEXT,
            source              TEXT NOT NULL,
            pdf_path            TEXT,
            created_at          TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(vendor_name, invoice_num, invoice_date)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS incident_tracker (
            incident_id             SERIAL PRIMARY KEY,
            ae_site_name            TEXT NOT NULL,
            ae_inverter_name        TEXT NOT NULL,
            site_id                 INTEGER REFERENCES site_registry(site_id),
            inverter_id             INTEGER REFERENCES inverter_registry(inverter_id),
            ae_alert_id             TEXT,
            ae_site_numeric_id      TEXT,
            ae_hardware_numeric_id  TEXT,
            ae_device_type          TEXT,
            device_type             TEXT NOT NULL,
            fault_type              TEXT,
            fault_details           TEXT,
            detected_at             TIMESTAMPTZ NOT NULL,
            duration_at_detection   TEXT,
            status                  TEXT NOT NULL DEFAULT 'MONITORING',
            priority                TEXT,
            daily_revenue_loss_usd  DOUBLE PRECISION,
            revenue_at_risk_7day_usd DOUBLE PRECISION,
            avg_truck_roll_cost_usd DOUBLE PRECISION,
            vendor_id               INTEGER REFERENCES vendor_contacts(vendor_id),
            dispatch_email_sent_at  TEXT,
            gmail_thread_id         TEXT,
            gmail_message_id        TEXT,
            last_vendor_reply_at    TEXT,
            escalation_draft_created INTEGER DEFAULT 0,
            quote_amount_usd        DOUBLE PRECISION,
            quote_detected_at       TEXT,
            approval_draft_created  INTEGER DEFAULT 0,
            vendor_confirmed        INTEGER DEFAULT 0,
            vendor_confirmed_at     TEXT,
            ae_normal_at            TEXT,
            google_task_id          TEXT,
            google_task_list_id     TEXT,
            notes                   TEXT,
            created_at              TIMESTAMPTZ DEFAULT NOW(),
            updated_at              TIMESTAMPTZ DEFAULT NOW(),
            closed_at               TEXT,
            full_site_outage        INTEGER DEFAULT 0,
            local_site_avg_pct      DOUBLE PRECISION,
            vendor_reply_quality    TEXT DEFAULT NULL
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_incident_detected_at
            ON incident_tracker(detected_at)
    """)

    # Idempotent migration patches for pre-existing databases
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'incident_tracker' AND column_name = 'vendor_reply_quality'
            ) THEN
                ALTER TABLE incident_tracker ADD COLUMN vendor_reply_quality TEXT DEFAULT NULL;
            END IF;
        END $$
    """)

    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'inverter_registry' AND column_name = 'last_cf_pct'
            ) THEN
                ALTER TABLE inverter_registry ADD COLUMN last_cf_pct DOUBLE PRECISION DEFAULT NULL;
                ALTER TABLE inverter_registry ADD COLUMN last_cf_status TEXT DEFAULT NULL;
                ALTER TABLE inverter_registry ADD COLUMN last_cf_date TEXT DEFAULT NULL;
                ALTER TABLE inverter_registry ADD COLUMN site_avg_cf_pct DOUBLE PRECISION DEFAULT NULL;
            END IF;
        END $$
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS dispatch_log (
            log_id          SERIAL PRIMARY KEY,
            ticket_id       UUID DEFAULT gen_random_uuid(),
            incident_id     INTEGER REFERENCES incident_tracker(incident_id),
            action          TEXT NOT NULL,
            mode            TEXT NOT NULL,
            to_email        TEXT,
            subject         TEXT,
            gmail_message_id TEXT,
            gmail_draft_id  TEXT,
            sent_at         TIMESTAMPTZ DEFAULT NOW(),
            notes           TEXT
        )
    """)

    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'dispatch_log' AND column_name = 'ticket_id'
            ) THEN
                ALTER TABLE dispatch_log ADD COLUMN ticket_id UUID DEFAULT gen_random_uuid();
                UPDATE dispatch_log SET ticket_id = gen_random_uuid() WHERE ticket_id IS NULL;
            END IF;
        END $$
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS cf_daily_summary (
            summary_id      SERIAL PRIMARY KEY,
            ae_site_name    TEXT NOT NULL,
            report_date     TEXT NOT NULL,
            avg_cf_pct      DOUBLE PRECISION,
            max_cf_pct      DOUBLE PRECISION,
            min_cf_pct      DOUBLE PRECISION,
            sun_hours       DOUBLE PRECISION,
            inverter_count  INTEGER,
            source_file     TEXT,
            created_at      TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(ae_site_name, report_date)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS om_scan_log (
            scan_id         SERIAL PRIMARY KEY,
            source_type     TEXT NOT NULL,
            source_id       TEXT,
            subject         TEXT,
            processed_at    TIMESTAMPTZ DEFAULT NOW(),
            result          TEXT,
            incident_id     INTEGER REFERENCES incident_tracker(incident_id),
            notes           TEXT
        )
    """)

    op.execute("INSERT INTO om_schema_version (version) VALUES (3) ON CONFLICT DO NOTHING")


def downgrade() -> None:
    pass
