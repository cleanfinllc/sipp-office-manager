"""Baseline schema for office_manager_db — all tables as of 2026-06-08.

Revision ID: 0001_omgr_baseline
Revises:
Create Date: 2026-06-08

All statements use CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS
so this is fully idempotent on existing databases.
"""
from __future__ import annotations

from alembic import op

revision = "0001_omgr_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS omgr_schema_version (
            version INTEGER PRIMARY KEY
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS runs (
            id              SERIAL PRIMARY KEY,
            agent_key       TEXT NOT NULL,
            agent_name      TEXT NOT NULL,
            triggered_by    TEXT DEFAULT 'manual',
            intent          TEXT,
            args            TEXT,
            started_at      TEXT NOT NULL,
            finished_at     TEXT,
            duration_secs   DOUBLE PRECISION,
            returncode      INTEGER,
            status          TEXT DEFAULT 'running',
            headline        TEXT,
            key_findings    TEXT,
            action_required INTEGER DEFAULT 0,
            action_items    TEXT,
            risk_level      TEXT DEFAULT 'low',
            full_summary    TEXT,
            reviewed_by     TEXT,
            stdout_tail     TEXT,
            stderr_tail     TEXT
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS routing_log (
            id              SERIAL PRIMARY KEY,
            logged_at       TEXT NOT NULL,
            user_request    TEXT,
            llm_model       TEXT,
            routed_to       TEXT,
            confidence      DOUBLE PRECISION,
            source          TEXT,
            reasoning       TEXT
        )
    """)

    op.execute("INSERT INTO omgr_schema_version (version) VALUES (1) ON CONFLICT DO NOTHING")

    op.execute("""
        CREATE TABLE IF NOT EXISTS bank_downloads (
            id            SERIAL PRIMARY KEY,
            bank_name     TEXT        NOT NULL,
            account_id    TEXT,
            month         TEXT        NOT NULL,
            filename      TEXT,
            filed_path    TEXT,
            status        TEXT        NOT NULL DEFAULT 'downloaded',
            downloaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            notes         TEXT,
            CONSTRAINT uq_bank_downloads_account_month UNIQUE (bank_name, account_id, month)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_bank_downloads_bank_month
            ON bank_downloads (bank_name, month)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS cash_balances (
            id             SERIAL           PRIMARY KEY,
            month          TEXT             NOT NULL,
            llc_name       TEXT             NOT NULL,
            bank_name      TEXT             NOT NULL,
            account_number TEXT             NOT NULL,
            account_type   TEXT,
            balance        DOUBLE PRECISION,
            fetch_method   TEXT             NOT NULL DEFAULT 'manual',
            fetched_at     TIMESTAMPTZ      NOT NULL DEFAULT NOW(),
            notes          TEXT,
            CONSTRAINT uq_cash_balances UNIQUE (month, llc_name, account_number)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_cash_balances_month ON cash_balances (month)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_cash_balances_llc ON cash_balances (llc_name, month)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS invoice_drafts (
            id               SERIAL      PRIMARY KEY,
            month            TEXT        NOT NULL,
            llc_name         TEXT        NOT NULL,
            gmail_draft_id   TEXT,
            gmail_message_id TEXT,
            subject          TEXT,
            invoice_filename TEXT,
            billing_flags    TEXT,
            status           TEXT        NOT NULL DEFAULT 'draft',
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            sent_at          TIMESTAMPTZ,
            CONSTRAINT uq_invoice_drafts UNIQUE (month, llc_name)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_invoice_drafts_month ON invoice_drafts (month)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS invoice_archives (
            id          SERIAL      PRIMARY KEY,
            month       TEXT        NOT NULL,
            llc_name    TEXT        NOT NULL,
            source_path TEXT        NOT NULL,
            dest_path   TEXT        NOT NULL,
            archived_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_invoice_archives UNIQUE (month, llc_name)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS bank_download_attempts (
            id          SERIAL      PRIMARY KEY,
            bank_name   TEXT        NOT NULL,
            account_id  TEXT        NOT NULL,
            month       TEXT        NOT NULL,
            attempt_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            outcome     TEXT        NOT NULL DEFAULT 'success',
            error_msg   TEXT,
            retry_count INTEGER     NOT NULL DEFAULT 0
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_bank_attempts_key
            ON bank_download_attempts (bank_name, account_id, month)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS cash_payments (
            id            SERIAL           PRIMARY KEY,
            month         TEXT             NOT NULL,
            llc_name      TEXT             NOT NULL,
            payment_type  TEXT             NOT NULL,
            amount        DOUBLE PRECISION NOT NULL,
            payee         TEXT,
            due_day       INTEGER          DEFAULT 25,
            notes         TEXT,
            source        TEXT             DEFAULT 'manual',
            created_at    TIMESTAMPTZ      DEFAULT NOW(),
            updated_at    TIMESTAMPTZ      DEFAULT NOW(),
            CONSTRAINT uq_cash_payments UNIQUE (month, llc_name)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_cash_payments_month ON cash_payments (month)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_cash_payments_llc ON cash_payments (llc_name, month)
    """)

    # Warehouse tables
    op.execute("""
        CREATE TABLE IF NOT EXISTS dim_llc (
            llc_name         TEXT PRIMARY KEY,
            short_name       TEXT,
            customer         TEXT,
            region           TEXT,
            system_kw_dc     DOUBLE PRECISION,
            ppa_rate_per_kwh DOUBLE PRECISION
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_ppa_revenue (
            id             INTEGER PRIMARY KEY,
            llc_name       TEXT,
            customer       TEXT,
            invoice_month  INTEGER,
            invoice_year   INTEGER,
            period_text    TEXT,
            total_amount   DOUBLE PRECISION,
            kwh_usage      DOUBLE PRECISION,
            effective_rate DOUBLE PRECISION,
            parse_status   TEXT
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_om_costs (
            id            INTEGER PRIMARY KEY,
            llc_name      TEXT,
            vendor_name   TEXT,
            cost_type     TEXT,
            invoice_date  TEXT,
            invoice_month INTEGER,
            invoice_year  INTEGER,
            amount_usd    DOUBLE PRECISION,
            notes         TEXT
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_ap_invoices (
            id           INTEGER PRIMARY KEY,
            vendor_name  TEXT,
            llc_name     TEXT,
            invoice_date TEXT,
            due_date     TEXT,
            amount_due   DOUBLE PRECISION,
            currency     TEXT,
            description  TEXT,
            status       TEXT
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_ar_matches (
            id               INTEGER PRIMARY KEY,
            llc_name         TEXT,
            invoice_month    INTEGER,
            invoice_year     INTEGER,
            invoice_amount   DOUBLE PRECISION,
            match_status     TEXT,
            match_confidence DOUBLE PRECISION,
            amount_delta     DOUBLE PRECISION,
            days_to_payment  INTEGER
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_incidents (
            id                       INTEGER PRIMARY KEY,
            ae_site_name             TEXT,
            llc_name                 TEXT,
            ae_inverter_name         TEXT,
            fault_type               TEXT,
            status                   TEXT,
            priority                 TEXT,
            detected_at              TEXT,
            resolved_at              TEXT,
            daily_revenue_loss_usd   DOUBLE PRECISION,
            revenue_at_risk_7day_usd DOUBLE PRECISION
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS monthly_pnl (
            llc_name      TEXT,
            invoice_year  INTEGER,
            invoice_month INTEGER,
            ppa_revenue   DOUBLE PRECISION,
            kwh_usage     DOUBLE PRECISION,
            om_cost       DOUBLE PRECISION,
            net_income    DOUBLE PRECISION,
            PRIMARY KEY (llc_name, invoice_year, invoice_month)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS site_summary (
            llc_name            TEXT PRIMARY KEY,
            short_name          TEXT,
            customer            TEXT,
            system_kw_dc        DOUBLE PRECISION,
            ppa_rate_per_kwh    DOUBLE PRECISION,
            total_ppa_revenue   DOUBLE PRECISION,
            total_kwh           DOUBLE PRECISION,
            total_om_cost       DOUBLE PRECISION,
            total_ap_amount     DOUBLE PRECISION,
            net_lifetime_income DOUBLE PRECISION,
            invoice_count       INTEGER,
            open_incidents      INTEGER
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS _warehouse_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS entity_calendar_events (
            id          SERIAL PRIMARY KEY,
            event_id    TEXT NOT NULL,
            event_date  DATE NOT NULL,
            event_title TEXT NOT NULL,
            entity_name TEXT,
            event_type  TEXT,
            state       TEXT,
            notes       TEXT,
            reminded_at TIMESTAMPTZ,
            scraped_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(event_id)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_cal_events_date ON entity_calendar_events(event_date)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS infra_health_checks (
            id           SERIAL PRIMARY KEY,
            check_name   TEXT NOT NULL,
            display_name TEXT NOT NULL,
            category     TEXT NOT NULL,
            status       TEXT NOT NULL,
            checked_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            response_ms  INTEGER,
            error_msg    TEXT,
            details      JSONB
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_infra_latest
            ON infra_health_checks(check_name, checked_at DESC)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS dashboard_roles (
            id          SERIAL PRIMARY KEY,
            name        TEXT NOT NULL UNIQUE,
            description TEXT,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS dashboard_users (
            id            SERIAL PRIMARY KEY,
            email         TEXT NOT NULL UNIQUE,
            display_name  TEXT,
            google_id     TEXT UNIQUE,
            password_hash TEXT,
            is_active     BOOLEAN NOT NULL DEFAULT FALSE,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_login_at TIMESTAMPTZ
        )
    """)

    # Idempotent: add password_hash to pre-existing tables that lack it
    op.execute("""
        ALTER TABLE dashboard_users ADD COLUMN IF NOT EXISTS password_hash TEXT
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS dashboard_user_roles (
            user_id    INTEGER NOT NULL REFERENCES dashboard_users(id) ON DELETE CASCADE,
            role_id    INTEGER NOT NULL REFERENCES dashboard_roles(id) ON DELETE CASCADE,
            granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            granted_by TEXT,
            PRIMARY KEY (user_id, role_id)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_dashboard_users_email ON dashboard_users(email)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_dashboard_users_google ON dashboard_users(google_id)
    """)

    op.execute("""
        INSERT INTO dashboard_roles (name, description) VALUES
            ('admin',     'Full access to all tabs and actions'),
            ('finance',   'AR Tools, Cash Mgmt, AP Tools, Entity Calendar'),
            ('field_ops', 'O&M Console (dispatch), Inverter Matrix'),
            ('analyst',   'Read-only: Overview, AR, Cash, Inverters, Calendar')
        ON CONFLICT (name) DO NOTHING
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS rbac_audit_log (
            id           SERIAL PRIMARY KEY,
            action       TEXT        NOT NULL,
            actor        TEXT,
            target_user  TEXT,
            detail       TEXT,
            ip_address   TEXT,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_audit_action ON rbac_audit_log(action)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_audit_actor ON rbac_audit_log(actor)
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_audit_created_at ON rbac_audit_log(created_at)
    """)

    # RAG vector store — requires pgvector extension (CREATE EXTENSION IF NOT EXISTS vector)
    op.execute("""
        CREATE TABLE IF NOT EXISTS rag_documents (
            id          SERIAL PRIMARY KEY,
            doc_type    TEXT NOT NULL,
            content     TEXT NOT NULL,
            embedding   vector(768),
            metadata    JSONB DEFAULT '{}',
            created_at  TIMESTAMPTZ DEFAULT NOW(),
            updated_at  TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS rag_type_idx ON rag_documents (doc_type)
    """)

    # IVFFlat index only if the vector extension is installed
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_extension WHERE extname = 'vector'
            ) THEN
                EXECUTE 'CREATE INDEX IF NOT EXISTS rag_emb_idx
                    ON rag_documents USING ivfflat (embedding vector_cosine_ops)
                    WITH (lists = 50)';
            END IF;
        END $$
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS system_job_status (
            job_name   TEXT PRIMARY KEY,
            last_run   TIMESTAMPTZ NOT NULL,
            status     TEXT NOT NULL DEFAULT 'ok',
            metadata   JSONB NOT NULL DEFAULT '{}'
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS dashboard_user_prompts (
            user_id    INTEGER PRIMARY KEY REFERENCES dashboard_users(id) ON DELETE CASCADE,
            prompts    JSONB NOT NULL DEFAULT '[]'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)


def downgrade() -> None:
    pass
