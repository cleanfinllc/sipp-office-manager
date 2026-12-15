-- Authoritative schema for all four Cloud SQL databases (om_db, ar_db, ap_db, office_manager_db).
-- SQLite fallback removed in Session 25 — this codebase is PostgreSQL-only.
-- ============================================================================
-- schema_postgres.sql — PostgreSQL DDL for sipp-office-manager
-- ============================================================================
-- Apply to each database: om_db, ar_db, ap_db, office_manager_db
--
-- Usage:
--   psql "dbname=om_db user=postgres" -f schema_postgres.sql
--   psql "dbname=ar_db user=postgres" -f schema_postgres.sql
--   psql "dbname=ap_db user=postgres" -f schema_postgres.sql
--   psql "dbname=office_manager_db user=postgres" -f schema_postgres.sql
--
-- All statements use IF NOT EXISTS so this is idempotent.
-- ============================================================================

-- ===== OM MANAGER TABLES =====================================================

CREATE TABLE IF NOT EXISTS om_schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  TIMESTAMPTZ DEFAULT NOW()
);

-- ===== PHASE 7: PORTFOLIO DIMENSION (om_db) ===================================

CREATE TABLE IF NOT EXISTS portfolios (
    portfolio_id  SERIAL PRIMARY KEY,
    config_id     TEXT NOT NULL UNIQUE,        -- 'port_1'
    legal_name    TEXT NOT NULL UNIQUE,
    short_name    TEXT,
    type          TEXT NOT NULL DEFAULT 'holding_company',
    asset_class   TEXT,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS site_registry (
site_id             SERIAL PRIMARY KEY,
    project_co            TEXT NOT NULL UNIQUE,
    -- Entity kind, mirrored from entities.json `type`. Not every row here is a
    -- project SPV: an entity owned outright (no debt, no PPA) is a legitimate
    -- entity but is not a "project company LLC". Without this, "list the
    -- project company LLCs" returned one row too many and the answering model
    -- dropped a real LLC at random to hit the count it expected.
    entity_type         TEXT DEFAULT 'spv',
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
    portfolio_id        INTEGER REFERENCES portfolios(portfolio_id),
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    updated_at          TIMESTAMPTZ DEFAULT NOW()
);

-- Phase 7: backfill portfolio_id for existing rows
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'site_registry' AND column_name = 'portfolio_id'
    ) THEN
        ALTER TABLE site_registry ADD COLUMN portfolio_id INTEGER REFERENCES portfolios(portfolio_id);
    END IF;
END $$;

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
);

-- Per-inverter daily CF history (om_db).
-- inverter_registry carries only the latest reading (last_cf_*), which is
-- overwritten every run, so nothing can answer "when did this inverter flip
-- to zero" or whether today's number is a trend or an outlier. That is also
-- why a healthy inverter leaves no trace for comparison. Every daily
-- per-inverter reading lands here instead, keyed by the registry FK (names
-- drift — see the "capacity (DC)" ticket-name suffix) and the report date.
--
-- cf_pct NULL = UNKNOWN (measured zero must never be represented as 0.0; a
-- parse/API failure is stored with status NULL and source set, never as a
-- plausible-looking number). energy_kwh is the raw measurement when the
-- feed serves it. rated_kw is the divisor actually used to compute cf_pct
-- when the feed supplies one (ae_lib's extracted ratedKw, which can be the
-- DC nameplate), falling back to the registry nameplate otherwise — it is
-- snapshotted because a missing divisor was exactly how an unreadable
-- reading became "0% -> non-working". status is
-- classified at ingest (normal|underperforming|non-working); NULL when the
-- reading itself is unknown. site_avg_cf_pct excludes unknowns and
-- non-working so a dead inverter can never drag the comparison bar down.
-- source records provenance: 'api' (AlsoEnergy BinData), 'brief' (Gmail
-- daily brief fallback), 'backfill_bindata' / 'backfill_incident'
-- (reconstructed history, never to be confused with measured daily capture).
CREATE TABLE IF NOT EXISTS inverter_cf_daily (
    id                SERIAL PRIMARY KEY,
    inverter_id       INTEGER NOT NULL REFERENCES inverter_registry(inverter_id),
    report_date       DATE NOT NULL,
    cf_pct            DOUBLE PRECISION,
    energy_kwh        DOUBLE PRECISION,
    hours_reported    INTEGER,
    rated_kw          DOUBLE PRECISION,
    status            TEXT,
    site_avg_cf_pct   DOUBLE PRECISION,
    source            TEXT NOT NULL,
    ae_site_name      TEXT NOT NULL,
    ae_inverter_name  TEXT NOT NULL,
    created_at        TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_inverter_cf_daily_inv_date UNIQUE (inverter_id, report_date)
);

CREATE INDEX IF NOT EXISTS ix_inverter_cf_daily_date ON inverter_cf_daily(report_date);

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
);

CREATE TABLE IF NOT EXISTS vendor_site_assignments (
    id              SERIAL PRIMARY KEY,
    vendor_id       INTEGER NOT NULL REFERENCES vendor_contacts(vendor_id),
    site_id         INTEGER REFERENCES site_registry(site_id),
    ae_site_name    TEXT,
    primary_vendor  INTEGER DEFAULT 0,
    notes           TEXT,
    UNIQUE(vendor_id, site_id)
);

CREATE TABLE IF NOT EXISTS invoice_history (
    invoice_id          SERIAL PRIMARY KEY,
    project_co            TEXT NOT NULL,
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
    -- QuickBooks rows: the transaction id and a line discriminator, so a QBO
    -- transaction is matched EXACTLY (not by `notes LIKE '%qbo:12%'`, which also
    -- matched 123 and 1234). status 'void' = a QBO row whose transaction is no
    -- longer in QuickBooks (amount zeroed, row kept; ledger rows are never deleted).
    qbo_txn_id          TEXT,
    qbo_line_key        TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'active',
    UNIQUE(vendor_name, invoice_num, invoice_date)
);
-- Mirror of migration om_db 0026 so this file re-applies to an existing database
-- (the index below references columns that an existing table would otherwise lack).
ALTER TABLE invoice_history ADD COLUMN IF NOT EXISTS qbo_txn_id TEXT;
ALTER TABLE invoice_history ADD COLUMN IF NOT EXISTS qbo_line_key TEXT NOT NULL DEFAULT '';
ALTER TABLE invoice_history ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active';
CREATE UNIQUE INDEX IF NOT EXISTS ux_invoice_history_qbo
    ON invoice_history (qbo_txn_id, project_co, cost_type, qbo_line_key)
    WHERE qbo_txn_id IS NOT NULL;

-- One row per PDF the invoice scanner has looked at, so each file is extracted
-- once. outcome: imported | known_invoice | probable_duplicate | duplicate_file.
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

-- The invoice scanner's review queue (was a JSON file on the container's
-- ephemeral disk that nothing read). status: open | resolved.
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

-- Learned QBO Class -> project_co mappings.
-- QuickBooks Class names drift from legal entity names ("Mapelwood", "Bayport Hbr
-- Solar LLC"). When the deterministic alias table misses, the QBO sync asks
-- Gemini to classify the Class and records the decision here so the next run is
-- deterministic. Written from containers where config/ is mounted read-only.
CREATE TABLE IF NOT EXISTS qbo_class_aliases (
    alias_id      SERIAL PRIMARY KEY,
    qbo_class     TEXT NOT NULL UNIQUE,
    project_co    TEXT NOT NULL,
    action        TEXT NOT NULL,          -- match | create
    confidence    DOUBLE PRECISION,
    reason        TEXT,
    created_at    TIMESTAMPTZ DEFAULT now()
);

-- (payee, expense account) -> O&M cost type, classified once per pair.
-- fetch-qbo-costs.py asks the LLM to screen each pair QuickBooks holds (is it an
-- O&M cost of the sites, and which type); amounts and splits stay in code.
-- decided_by 'human' is never overwritten by a model verdict; status 'review'
-- (below the confidence floor) is not counted until a person decides it.
-- cost_type is one of om-config paths.cost_types, or 'not_om'.
CREATE TABLE IF NOT EXISTS qbo_payee_types (
    payee_type_id SERIAL PRIMARY KEY,
    vendor        TEXT NOT NULL,
    account       TEXT NOT NULL,
    cost_type     TEXT NOT NULL,
    confidence    DOUBLE PRECISION,
    reason        TEXT,
    decided_by    TEXT NOT NULL DEFAULT 'llm',      -- llm | human
    status        TEXT NOT NULL DEFAULT 'review',   -- accepted | review
    prompt_hash   TEXT,
    created_at    TIMESTAMPTZ DEFAULT now(),
    updated_at    TIMESTAMPTZ DEFAULT now(),
    UNIQUE (vendor, account)
);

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
    -- Where the ticket came from. 'alsoenergy' (telemetry) is the default;
    -- 'vendor_email' and 'manual' cover site issues with no monitoring signal
    -- (wasp nests, weeds, blocked access) that still need the dispatch/quote/
    -- approval/closeout lifecycle. work_category maps to
    -- vendor_contacts.specialty for routing.
    origin                  TEXT DEFAULT 'alsoenergy',
    work_category           TEXT,
    report_message_id       TEXT,
    reported_by             TEXT,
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
);

CREATE INDEX IF NOT EXISTS ix_incident_detected_at
    ON incident_tracker(detected_at);

-- Migration: add vendor_reply_quality column to existing databases
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'incident_tracker' AND column_name = 'vendor_reply_quality'
    ) THEN
        ALTER TABLE incident_tracker ADD COLUMN vendor_reply_quality TEXT DEFAULT NULL;
    END IF;
END $$;

-- Migration: add CF status columns to inverter_registry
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
END $$;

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
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'dispatch_log' AND column_name = 'ticket_id'
    ) THEN
        ALTER TABLE dispatch_log ADD COLUMN ticket_id UUID DEFAULT gen_random_uuid();
        UPDATE dispatch_log SET ticket_id = gen_random_uuid() WHERE ticket_id IS NULL;
    END IF;
END $$;

-- A draft is recorded as 'draft_pending' BEFORE it is created, then
-- 'draft_created' (core/db_items.create_draft_once). NULL = legacy complete row.
ALTER TABLE dispatch_log ADD COLUMN IF NOT EXISTS status TEXT;
CREATE INDEX IF NOT EXISTS ix_dispatch_log_pending
    ON dispatch_log(incident_id, action) WHERE status = 'draft_pending';

-- ── O&M case agent (migrations/om_db/0030_agentic_case_loop) ─────────────────
-- A run is one short pass; Postgres is the durable state (no LangGraph
-- checkpointer). agent_runs' UNIQUE key IS the idempotency guarantee.
-- status: queued | running | ok | degraded | failed. Re-claimable (same key):
-- queued (a dashboard run), degraded with error = executor.LLM_UNAVAILABLE,
-- failed with error 'crash: ...', and a stale running row — up to MAX_ATTEMPTS.
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id          SERIAL PRIMARY KEY,
    incident_id     INTEGER NOT NULL REFERENCES incident_tracker(incident_id),
    trigger         TEXT NOT NULL,
    trigger_key     TEXT NOT NULL,
    case_hash       TEXT,
    model           TEXT,
    prompt_hash     TEXT,
    prompt_tokens   INTEGER,
    output_tokens   INTEGER,
    thought_tokens  INTEGER,
    status          TEXT NOT NULL DEFAULT 'ok',
    error           TEXT,
    started_at      TIMESTAMPTZ DEFAULT NOW(),
    finished_at     TIMESTAMPTZ,
    UNIQUE (incident_id, trigger, trigger_key)
);
CREATE INDEX IF NOT EXISTS ix_agent_runs_incident
    ON agent_runs (incident_id, started_at DESC);
-- migrations/om_db/0031: retries bounded by count and by the FIRST attempt's age
-- (a re-claim resets started_at, so a window on started_at never closed).
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS first_started_at TIMESTAMPTZ;
UPDATE agent_runs SET first_started_at = COALESCE(started_at, NOW())
 WHERE first_started_at IS NULL;
ALTER TABLE agent_runs ALTER COLUMN first_started_at SET DEFAULT NOW();

-- The decision record AND the label stream: every human approve/reject/edit is a
-- supervised example; edited_args is kept apart from args so the difference is
-- recoverable.
CREATE TABLE IF NOT EXISTS agent_proposals (
    proposal_id     SERIAL PRIMARY KEY,
    run_id          INTEGER REFERENCES agent_runs(run_id) ON DELETE SET NULL,
    incident_id     INTEGER NOT NULL REFERENCES incident_tracker(incident_id),
    action          TEXT NOT NULL,
    args            JSONB NOT NULL DEFAULT '{}',
    args_hash       TEXT NOT NULL,
    rationale       TEXT,
    evidence_refs   JSONB,
    confidence      REAL,
    mode            TEXT NOT NULL DEFAULT 'shadow',
    status          TEXT NOT NULL DEFAULT 'shadow',
    blocked_reason  TEXT,
    decided_by      TEXT,
    decided_at      TIMESTAMPTZ,
    edited_args     JSONB,
    executed_at     TIMESTAMPTZ,
    result          JSONB,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_proposals_live_uidx
    ON agent_proposals (incident_id, action, args_hash)
    WHERE status IN ('pending', 'shadow');
CREATE INDEX IF NOT EXISTS ix_agent_proposals_incident
    ON agent_proposals (incident_id, created_at DESC);

CREATE TABLE IF NOT EXISTS mail_cursor (
    purpose     TEXT NOT NULL,
    provider    TEXT NOT NULL,
    mailbox     TEXT NOT NULL DEFAULT '',
    cursor      TEXT NOT NULL,
    updated_at  TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (purpose, provider, mailbox)
);

ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS follow_up_at DATE;
ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS follow_up_reason TEXT;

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
    -- energy_kwh / inverters_reporting: how much of the site actually spoke.
    -- inverter_count is what the feed DISCOVERED; inverters_reporting is how
    -- many returned at least one reading. NULL = the writer did not record it
    -- (rows written before 2026-11) — the KPI job then treats coverage as
    -- unverifiable rather than complete.
    energy_kwh          DOUBLE PRECISION,
    inverters_reporting INTEGER,
    UNIQUE(ae_site_name, report_date)
);
ALTER TABLE cf_daily_summary ADD COLUMN IF NOT EXISTS energy_kwh DOUBLE PRECISION;
ALTER TABLE cf_daily_summary ADD COLUMN IF NOT EXISTS inverters_reporting INTEGER;

CREATE TABLE IF NOT EXISTS om_scan_log (
    scan_id         SERIAL PRIMARY KEY,
    source_type     TEXT NOT NULL,
    source_id       TEXT,
    subject         TEXT,
    processed_at    TIMESTAMPTZ DEFAULT NOW(),
    result          TEXT,
    incident_id     INTEGER REFERENCES incident_tracker(incident_id),
    notes           TEXT
);

-- Vendor correspondence matched to a ticket: the service report, completion
-- note, invoice or payment that proves what happened. Written by
-- 7-vendor-correspondence.py, one row per (ticket, message). The row IS the
-- idempotency key — a message linked once is never re-applied — and it is what
-- a human sees next to the Close button. kind: proposal | scheduling |
-- service_report | completion | invoice | payment_confirmation | statement |
-- question | other.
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

-- Seed schema version
INSERT INTO om_schema_version (version) VALUES (3) ON CONFLICT DO NOTHING;


-- ===== AR CHECKER TABLES =====================================================

CREATE TABLE IF NOT EXISTS ar_schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS ppa_invoices (
    id                  SERIAL PRIMARY KEY,
    project_co            TEXT NOT NULL,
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
);

CREATE UNIQUE INDEX IF NOT EXISTS ix_ppa_invoices_path
    ON ppa_invoices(pdf_path);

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
);

CREATE INDEX IF NOT EXISTS ix_bank_deposits_entity_period
    ON bank_deposits(entity, txn_year, txn_month);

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
);

CREATE UNIQUE INDEX IF NOT EXISTS ix_ar_matches_invoice
    ON ar_matches(invoice_id);

CREATE TABLE IF NOT EXISTS deposit_invoice_links (
    id                SERIAL PRIMARY KEY,
    deposit_id        INTEGER NOT NULL REFERENCES bank_deposits(id),
    invoice_id        INTEGER NOT NULL REFERENCES ppa_invoices(id),
    allocation_amount DOUBLE PRECISION,
    match_type        TEXT,
    linked_at         TEXT,
    UNIQUE(deposit_id, invoice_id)
);

CREATE INDEX IF NOT EXISTS ix_dil_invoice
    ON deposit_invoice_links(invoice_id);

CREATE INDEX IF NOT EXISTS ix_dil_deposit
    ON deposit_invoice_links(deposit_id);

CREATE TABLE IF NOT EXISTS scan_log (
    id          SERIAL PRIMARY KEY,
    scan_type   TEXT NOT NULL,
    pdf_path    TEXT NOT NULL,
    status      TEXT NOT NULL,
    message     TEXT,
    scanned_at  TEXT NOT NULL
);

-- Seed schema version
INSERT INTO ar_schema_version (version) VALUES (2) ON CONFLICT DO NOTHING;


-- ===== AP CHECKER TABLES =====================================================

CREATE TABLE IF NOT EXISTS ap_schema_version (
    version      INTEGER NOT NULL,
    applied_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS invoices (
    id                   SERIAL PRIMARY KEY,

    -- Gmail provenance
    gmail_message_id     TEXT NOT NULL,
    gmail_thread_id      TEXT,
    email_sender         TEXT,
    email_subject        TEXT,
    email_received_at    TEXT,

    -- Attachment info
    attachment_filename  TEXT,
    attachment_mime      TEXT,
    inbox_path           TEXT,
    filed_path           TEXT,

    -- LLM-extracted fields
    vendor_name          TEXT,
    invoice_number       TEXT,
    invoice_date         TEXT,
    due_date             TEXT,
    amount_due           DOUBLE PRECISION,
    currency             TEXT DEFAULT 'USD',
    billed_to_llc        TEXT,
    description          TEXT,

    -- Routing
    vendor_folder        TEXT,
    vendor_match_score   DOUBLE PRECISION,

    -- Google Tasks
    google_tasklist_id   TEXT,
    google_task_id       TEXT,

    -- Lifecycle
    -- Authoritative status enum (source of truth for the AP lifecycle):
    --   fetched → pending_approval → approved → filed | unrouted
    --   review (ambiguous, AP Inbox Triage) · dismissed (cancelled) · error (any step)
    --   deleted (terminal) = hidden everywhere, never removed: the dashboard
    --     delete action and scripts/dedup-cleanup.py set it; a DELETE is how
    --     219 rows vanished on 2026-10-13/14 with no record of what they were
    --   paid (terminal) = settled outside the approval queue: a historical
    --     invoice ingested by a backfill (`--historical-paid-days N`) is parsed
    --     for the record, filed, and marked paid instead of pending_approval
    --   parsed = legacy, still accepted on reads for back-compat
    status               TEXT NOT NULL DEFAULT 'fetched',
    -- Set by step1 when `--historical-paid-days N` is given and the email is
    -- older than N days at intake; step2 then lands the row as `paid`.
    historical           BOOLEAN NOT NULL DEFAULT FALSE,
    paid_at              TEXT,
    classification       TEXT,                       -- 'invoice','payment_notice','credit_memo','report','other'; step 1/2 add 'non_pdf_invoice' (a non-PDF that looks like a bill), 'non_pdf_attachment', 'duplicate' (a person's promote makes it 'duplicate_ok')
    error_message        TEXT,

    fetched_at           TEXT,
    parsed_at            TEXT,
    task_created_at      TEXT,
    filed_at             TEXT,

    -- Duplicate detection (migration 0005). SHA-256 of the attachment bytes:
    -- step 1 skips a document it already holds whatever its filename, and
    -- ingests (annotating) a same-NAME document with different bytes.
    content_sha256       TEXT,
    -- Human-readable annotation from intake/parse ("same filename as invoice
    -- #N", "Needs review: could not read the amount"); shown as a tooltip.
    intake_note          TEXT,

    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Trigger to keep updated_at current
CREATE OR REPLACE FUNCTION invoices_updated_at_fn()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS invoices_updated_at ON invoices;
CREATE TRIGGER invoices_updated_at
    AFTER UPDATE ON invoices
    FOR EACH ROW
    EXECUTE FUNCTION invoices_updated_at_fn();

-- Composite unique: one Gmail message can have multiple PDF attachments
CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_gmail_msg_attachment
    ON invoices(gmail_message_id, attachment_filename);

CREATE INDEX IF NOT EXISTS idx_invoices_status       ON invoices(status);
CREATE INDEX IF NOT EXISTS idx_invoices_gmail_msg    ON invoices(gmail_message_id);
CREATE INDEX IF NOT EXISTS idx_invoices_vendor       ON invoices(vendor_name);
CREATE INDEX IF NOT EXISTS idx_invoices_due_date     ON invoices(due_date);
-- Mirror of migration ap_db 0005 (same reason as above).
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS content_sha256 TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS intake_note TEXT;
CREATE INDEX IF NOT EXISTS idx_invoices_content_sha256 ON invoices(content_sha256);

-- Migration: drop old single-column UNIQUE if upgrading from schema v1
-- (Safe to re-run; IF EXISTS prevents error if already dropped.)
DO $$
BEGIN
    -- Remove the old single-column unique constraint if it exists
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'invoices_gmail_message_id_key'
          AND conrelid = 'invoices'::regclass
    ) THEN
        ALTER TABLE invoices DROP CONSTRAINT invoices_gmail_message_id_key;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS ap_scan_log (
    id               SERIAL PRIMARY KEY,
    gmail_message_id TEXT NOT NULL,
    processed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    result           TEXT,
    notes            TEXT
);

CREATE INDEX IF NOT EXISTS idx_ap_scan_log_msg ON ap_scan_log(gmail_message_id);

-- AP Triage Audit Log — tracks all inbox triage actions for compliance
CREATE TABLE IF NOT EXISTS ap_triage_log (
    id              SERIAL PRIMARY KEY,
    action          TEXT NOT NULL,              -- 'move', 'rename_folder', 'rescan', 'promote', 'dismiss'
    file_path       TEXT,                       -- source file path (if applicable)
    dest_path       TEXT,                       -- destination path (if applicable)
    old_name        TEXT,                       -- old folder name (for rename)
    new_name        TEXT,                       -- new folder name (for rename)
    vendor_suggested TEXT,                      -- AI-suggested vendor (if applicable)
    confidence      REAL,                       -- AI confidence score (if applicable)
    classification  TEXT,                       -- 'invoice' or 'review' (for rescan)
    reason          TEXT,                       -- reason/details
    performed_by    TEXT DEFAULT 'dashboard',   -- 'dashboard' or user identifier
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ap_triage_log_action ON ap_triage_log(action);
CREATE INDEX IF NOT EXISTS idx_ap_triage_log_created ON ap_triage_log(created_at);

-- Vendor -> filing folder registry (2026-12-13). One folder per vendor: step 4
-- files every later bill of a registered vendor there with no LLM call, so a
-- vendor's bills cannot scatter across folders the way per-row Gemini picks
-- scattered one insurer's seven bills over five. 'proposed' = recorded by the
-- first filing or by the audit; 'confirmed' = a person approved it. Both route.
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

-- Migration: add classification column to invoices for existing databases
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'invoices' AND column_name = 'classification'
    ) THEN
        ALTER TABLE invoices ADD COLUMN classification TEXT;
        COMMENT ON COLUMN invoices.classification IS 'invoice, payment_notice, credit_memo, report, or other';
    END IF;
END $$;

-- Seed schema version
INSERT INTO ap_schema_version (version) VALUES (1) ON CONFLICT DO NOTHING;


-- ===== OFFICE MANAGER TABLES =================================================

CREATE TABLE IF NOT EXISTS omgr_schema_version (
    version INTEGER PRIMARY KEY
);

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
    -- Which image produced this run: '<sha>[-dirty]@<build_time>'. Only
    -- modules/ and config/ are bind-mounted, so a container left running
    -- across a fix serves old code and its failures look live.
    code_version    TEXT,
    stdout_tail     TEXT,
    stderr_tail     TEXT,
    -- Correlation metadata (alembic 0015_runs_correlation). Present in the
    -- migration chain and on every deployed database; absent here until
    -- 2026-09-01, so a database built from this file alone lacked them.
    entry_trace         TEXT,
    correlation_quality TEXT DEFAULT 'none',
    thread_id           TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_entry_trace ON runs (entry_trace);
CREATE INDEX IF NOT EXISTS idx_runs_thread_id   ON runs (thread_id);

CREATE TABLE IF NOT EXISTS routing_log (
    id              SERIAL PRIMARY KEY,
    logged_at       TEXT NOT NULL,
    user_request    TEXT,
    llm_model       TEXT,
    routed_to       TEXT,
    confidence      DOUBLE PRECISION,
    source          TEXT,
    reasoning       TEXT
);

-- LLM audit trail: exact prompt/response behind Router.classify_intent and
-- Supervisor.review_output. Both are single-shot LLM calls whose only output
-- was previously a derived verdict (routing_log.reasoning / runs.risk_level) —
-- this preserves the raw exchange so a HIGH-risk verdict or a routing decision
-- can be reconstructed after the fact. Written only by core/llm_audit.py.
CREATE TABLE IF NOT EXISTS llm_audit_log (
    id              SERIAL PRIMARY KEY,
    call_site       TEXT NOT NULL,      -- 'router.classify_intent' | 'supervisor.review_output'
    -- CASCADE, not SET NULL: chk_llm_audit_log_owner below requires every row
    -- to name an owner, so nulling the FK on delete produced a row the CHECK
    -- rejects — `DELETE FROM runs` failed outright with CheckViolation once any
    -- audit row existed for that run, which is every run the supervisor
    -- reviewed. An audit row whose owner is gone cannot be traced back to a
    -- decision anyway, so it goes with it.
    run_id          INTEGER REFERENCES runs(id) ON DELETE CASCADE,
    routing_log_id  INTEGER REFERENCES routing_log(id) ON DELETE CASCADE,
    model           TEXT,
    prompt          TEXT,               -- tail-truncated, see PROMPT_MAX_CHARS
    response        TEXT,               -- tail-truncated, see RESPONSE_MAX_CHARS
    latency_ms      INTEGER,
    error           TEXT,
    created_at      TEXT NOT NULL,
    CONSTRAINT chk_llm_audit_log_owner CHECK (run_id IS NOT NULL OR routing_log_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_llm_audit_log_run_id         ON llm_audit_log (run_id);
CREATE INDEX IF NOT EXISTS idx_llm_audit_log_routing_log_id ON llm_audit_log (routing_log_id);
CREATE INDEX IF NOT EXISTS idx_llm_audit_log_call_site      ON llm_audit_log (call_site);

-- AE Live query log: the LangGraph ReAct agent's tool_trace (core/ae_analyst.py
-- AEAnalyst.answer()) is already computed but was discarded by every caller.
-- AE Live never creates a `runs` row and bypasses Supervisor, so this is a
-- standalone table, not a runs/llm_audit_log FK — a conversational Q&A with a
-- tool-call sequence isn't shaped like a subprocess agent run. Written only by
-- core/ae_query_log.py.
CREATE TABLE IF NOT EXISTS ae_query_log (
    id            SERIAL PRIMARY KEY,
    question      TEXT NOT NULL,
    answer        TEXT,
    tool_trace    TEXT,                 -- JSON list of {tool, args, result_preview}
    allowed_llcs  TEXT,                 -- JSON list, or NULL = unscoped/full access
    model         TEXT,
    source        TEXT,                 -- 'cli' | 'dashboard_chat'
    duration_ms   INTEGER,
    error         TEXT,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ae_query_log_created_at ON ae_query_log (created_at);

-- Seed schema version
INSERT INTO omgr_schema_version (version) VALUES (1) ON CONFLICT DO NOTHING;

-- Bank statement download history (bank-downloader agent)
CREATE TABLE IF NOT EXISTS bank_downloads (
    id            SERIAL PRIMARY KEY,
    bank_name     TEXT        NOT NULL,
    account_id    TEXT,
    month         TEXT        NOT NULL,        -- YYYY-MM
    filename      TEXT,
    filed_path    TEXT,
    status        TEXT        NOT NULL DEFAULT 'downloaded',
    downloaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    notes         TEXT,
    CONSTRAINT uq_bank_downloads_account_month UNIQUE (bank_name, account_id, month)
);

CREATE INDEX IF NOT EXISTS idx_bank_downloads_bank_month
    ON bank_downloads (bank_name, month);

-- Cash balance fetch history (cash-management agent)
CREATE TABLE IF NOT EXISTS cash_balances (
    id             SERIAL           PRIMARY KEY,
    month          TEXT             NOT NULL,
    project_co       TEXT             NOT NULL,
    bank_name      TEXT             NOT NULL,
    account_number TEXT             NOT NULL,
    account_type   TEXT,                           -- 'operating' | 'control'
    balance        DOUBLE PRECISION,
    fetch_method   TEXT             NOT NULL DEFAULT 'manual',  -- manual | plaid | playwright
    fetched_at     TIMESTAMPTZ      NOT NULL DEFAULT NOW(),
    notes          TEXT,
    -- The date the balance was actually read. `month` is the PAYMENT month the
    -- run was labelled for (the 25th labels the NEXT month), so it cannot say
    -- which month-end a balance belongs to; DSCR bank_delta selects on this.
    as_of_date     DATE,
    CONSTRAINT uq_cash_balances UNIQUE (month, project_co, account_number)
);
ALTER TABLE cash_balances ADD COLUMN IF NOT EXISTS as_of_date DATE;
CREATE INDEX IF NOT EXISTS idx_cash_balances_month ON cash_balances (month);
CREATE INDEX IF NOT EXISTS idx_cash_balances_llc   ON cash_balances (project_co, month);

-- Invoice draft & send tracking (invoicing agent)
CREATE TABLE IF NOT EXISTS invoice_drafts (
    id               SERIAL      PRIMARY KEY,
    month            TEXT        NOT NULL,
    project_co         TEXT        NOT NULL,
    gmail_draft_id   TEXT,
    gmail_message_id TEXT,                         -- set when actually sent
    subject          TEXT,
    invoice_filename TEXT,
    billing_flags    TEXT,                         -- JSON array of flag strings
    status           TEXT        NOT NULL DEFAULT 'draft',  -- draft | sent | failed
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at          TIMESTAMPTZ,
    CONSTRAINT uq_invoice_drafts UNIQUE (month, project_co)
);
CREATE INDEX IF NOT EXISTS idx_invoice_drafts_month ON invoice_drafts (month);

-- Invoice archive completions (invoicing agent)
CREATE TABLE IF NOT EXISTS invoice_archives (
    id          SERIAL      PRIMARY KEY,
    month       TEXT        NOT NULL,
    project_co    TEXT        NOT NULL,
    source_path TEXT        NOT NULL,
    dest_path   TEXT        NOT NULL,
    archived_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_invoice_archives UNIQUE (month, project_co)
);

-- Bank download attempt log (bank-downloader agent — complements bank_downloads)
CREATE TABLE IF NOT EXISTS bank_download_attempts (
    id          SERIAL      PRIMARY KEY,
    bank_name   TEXT        NOT NULL,
    account_id  TEXT        NOT NULL,
    month       TEXT        NOT NULL,
    attempt_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- outcome vocabulary (bank-downloader agent):
    --   success     — statement saved
    --   failed      — automation tried and raised; handed to a human via pause()
    --   manual      — skip_auto: a human was asked to download it; nothing attempted
    --   manual_only — bank skipped by config on an unattended run
    outcome     TEXT        NOT NULL DEFAULT 'success',
    error_msg   TEXT,
    retry_count INTEGER     NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bank_attempts_key
    ON bank_download_attempts (bank_name, account_id, month);

-- Loan / lease payment schedule (cash-management agent)
CREATE TABLE IF NOT EXISTS cash_payments (
    id            SERIAL           PRIMARY KEY,
    month         TEXT             NOT NULL,
    project_co      TEXT             NOT NULL,
    payment_type  TEXT             NOT NULL,        -- 'sale_leaseback' | 'loan'
    amount        DOUBLE PRECISION NOT NULL,
    payee         TEXT,
    due_day       INTEGER          DEFAULT 25,
    notes         TEXT,
    source        TEXT             DEFAULT 'manual', -- manual | seed_from_json | fallback_from_YYYY-MM
    created_at    TIMESTAMPTZ      DEFAULT NOW(),
    updated_at    TIMESTAMPTZ      DEFAULT NOW(),
    CONSTRAINT uq_cash_payments UNIQUE (month, project_co)
);
CREATE INDEX IF NOT EXISTS idx_cash_payments_month ON cash_payments (month);
CREATE INDEX IF NOT EXISTS idx_cash_payments_llc   ON cash_payments (project_co, month);

-- ===== ORCHESTRATOR (office_manager_db) =======================================
-- core/orchestrator: one row per chat turn the orchestrator answered, and one
-- per action it proposed. A proposal is approved or rejected by a person; the
-- executor claims the row atomically (status 'proposed' -> 'approving') so two
-- clicks cannot both execute. `observed` is the set of inverters/tickets the
-- turn looked at, which the policy re-checks at approval time.

CREATE TABLE IF NOT EXISTS orchestrator_turns (
    turn_id         SERIAL PRIMARY KEY,
    session_id      TEXT NOT NULL,
    actor           TEXT,
    message         TEXT NOT NULL,
    intent          TEXT,
    recipe          TEXT,
    params          JSONB,
    answer          TEXT,
    sources         JSONB,
    tool_trace      JSONB,
    observed        JSONB,
    prompt_tokens   INTEGER,
    output_tokens   INTEGER,
    thought_tokens  INTEGER,
    status          TEXT NOT NULL DEFAULT 'ok',
    error           TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_orchestrator_turns_session
    ON orchestrator_turns (session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS orchestrator_actions (
    action_id       SERIAL PRIMARY KEY,
    turn_id         INTEGER REFERENCES orchestrator_turns(turn_id) ON DELETE SET NULL,
    session_id      TEXT,
    action          TEXT NOT NULL,
    args            JSONB NOT NULL DEFAULT '{}',
    args_hash       TEXT NOT NULL,
    label           TEXT,
    rationale       TEXT,
    mode            TEXT NOT NULL DEFAULT 'shadow',
    status          TEXT NOT NULL DEFAULT 'shadow',
    blocked_reason  TEXT,
    observed        JSONB,
    proposed_by     TEXT,
    decided_by      TEXT,
    decided_at      TIMESTAMPTZ,
    executed_at     TIMESTAMPTZ,
    result          JSONB,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_orchestrator_actions_pending
    ON orchestrator_actions (action, args_hash) WHERE status IN ('proposed', 'approving');
CREATE INDEX IF NOT EXISTS ix_orchestrator_actions_turn
    ON orchestrator_actions (turn_id);


-- ===== WAREHOUSE TABLES (office_manager_db) ===================================
-- Materialized cross-database analytics snapshot, rebuilt by warehouse_builder.py

CREATE TABLE IF NOT EXISTS dim_llc (
    project_co       TEXT PRIMARY KEY,
    short_name       TEXT,
    customer         TEXT,
    region           TEXT,
    system_kw_dc     DOUBLE PRECISION,
    ppa_rate_per_kwh DOUBLE PRECISION,
    portfolio        TEXT
);

CREATE TABLE IF NOT EXISTS fact_ppa_revenue (
    id             INTEGER PRIMARY KEY,
    project_co       TEXT,
    customer       TEXT,
    invoice_month  INTEGER,
    invoice_year   INTEGER,
    period_text    TEXT,
    total_amount   DOUBLE PRECISION,
    kwh_usage      DOUBLE PRECISION,
    effective_rate DOUBLE PRECISION,
    parse_status   TEXT
);

CREATE TABLE IF NOT EXISTS fact_om_costs (
    id            INTEGER PRIMARY KEY,
    project_co      TEXT,
    vendor_name   TEXT,
    cost_type     TEXT,
    invoice_date  TEXT,
    invoice_month INTEGER,
    invoice_year  INTEGER,
    amount_usd    DOUBLE PRECISION,
    notes         TEXT
);

CREATE TABLE IF NOT EXISTS fact_ap_invoices (
    id           INTEGER PRIMARY KEY,
    vendor_name  TEXT,
    project_co     TEXT,
    invoice_date TEXT,
    due_date     TEXT,
    amount_due   DOUBLE PRECISION,
    currency     TEXT,
    description  TEXT,
    status       TEXT
);

CREATE TABLE IF NOT EXISTS fact_ar_matches (
    id               INTEGER PRIMARY KEY,
    project_co         TEXT,
    invoice_month    INTEGER,
    invoice_year     INTEGER,
    invoice_amount   DOUBLE PRECISION,
    match_status     TEXT,
    match_confidence DOUBLE PRECISION,
    amount_delta     DOUBLE PRECISION,
    days_to_payment  INTEGER
);

CREATE TABLE IF NOT EXISTS fact_incidents (
    id                       INTEGER PRIMARY KEY,
    ae_site_name             TEXT,
    project_co                 TEXT,
    ae_inverter_name         TEXT,
    fault_type               TEXT,
    status                   TEXT,
    priority                 TEXT,
    detected_at              TEXT,
    resolved_at              TEXT,
    daily_revenue_loss_usd   DOUBLE PRECISION,
    revenue_at_risk_7day_usd DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS monthly_pnl (
    project_co      TEXT,
    invoice_year  INTEGER,
    invoice_month INTEGER,
    ppa_revenue   DOUBLE PRECISION,
    kwh_usage     DOUBLE PRECISION,
    om_cost       DOUBLE PRECISION,
    net_income    DOUBLE PRECISION,
    PRIMARY KEY (project_co, invoice_year, invoice_month)
);

CREATE TABLE IF NOT EXISTS site_summary (
    project_co            TEXT PRIMARY KEY,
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
);

CREATE TABLE IF NOT EXISTS _warehouse_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- ===== ENTITY CALENDAR (office_manager_db) ====================================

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
    -- InCorp's dateTimeCompleted. NULL means the filing is still open, which is
    -- what drives reminders: an item whose due date has passed and which is
    -- still open is OVERDUE and must keep alerting. Without this column the
    -- agent could only ask "is it due in the next 14 days?", so an unfiled
    -- annual report went silent the day after it was due.
    completed_at TIMESTAMPTZ,
    scraped_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(event_id)
);
ALTER TABLE entity_calendar_events ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ;
-- 'active' | 'superseded'. A row the (complete) InCorp calendar no longer
-- contains (a due date moved under the old hash key) is superseded, never
-- deleted, and leaves every reminder and dashboard query.
ALTER TABLE entity_calendar_events ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active';
CREATE INDEX IF NOT EXISTS idx_cal_events_date ON entity_calendar_events(event_date);

-- ===== INFRA HEALTH CHECKS (office_manager_db) ================================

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
);
CREATE INDEX IF NOT EXISTS idx_infra_latest ON infra_health_checks(check_name, checked_at DESC);

-- ===== RBAC TABLES (office_manager_db) =========================================

CREATE TABLE IF NOT EXISTS dashboard_roles (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    description TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS dashboard_users (
    id            SERIAL PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    display_name  TEXT,
    google_id     TEXT UNIQUE,
    password_hash TEXT,
    is_active     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login_at TIMESTAMPTZ
);
ALTER TABLE dashboard_users ADD COLUMN IF NOT EXISTS password_hash TEXT;

CREATE TABLE IF NOT EXISTS dashboard_user_roles (
    user_id    INTEGER NOT NULL REFERENCES dashboard_users(id) ON DELETE CASCADE,
    role_id    INTEGER NOT NULL REFERENCES dashboard_roles(id) ON DELETE CASCADE,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    granted_by TEXT,
    PRIMARY KEY (user_id, role_id)
);

CREATE INDEX IF NOT EXISTS idx_dashboard_users_email  ON dashboard_users(email);
CREATE INDEX IF NOT EXISTS idx_dashboard_users_google ON dashboard_users(google_id);

INSERT INTO dashboard_roles (name, description) VALUES
    ('admin',     'Full access to all tabs and actions'),
    ('finance',   'AR Tools, Cash Mgmt, AP Tools, Entity Calendar'),
    ('field_ops', 'O&M Console (dispatch), Inverter Matrix'),
    ('analyst',   'Read-only: Overview, AR, Cash, Inverters, Calendar')
ON CONFLICT (name) DO NOTHING;

-- Bootstrap admin is seeded at runtime by apply_rbac_schema.py via DASHBOARD_ADMIN_EMAIL env var.

-- ── Audit log ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS rbac_audit_log (
    id           SERIAL PRIMARY KEY,
    action       TEXT        NOT NULL,
    actor        TEXT,
    target_user  TEXT,
    detail       TEXT,
    ip_address   TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_action     ON rbac_audit_log(action);
CREATE INDEX IF NOT EXISTS idx_audit_actor       ON rbac_audit_log(actor);
CREATE INDEX IF NOT EXISTS idx_audit_created_at  ON rbac_audit_log(created_at);

-- ===== RAG VECTOR STORE (office_manager_db) ==================================
-- Requires: CREATE EXTENSION IF NOT EXISTS vector;  (run via enable-pgvector action)
-- Used by core/vector_store.py for RAG-augmented routing, SQL generation, and AE live.

CREATE TABLE IF NOT EXISTS rag_documents (
    id             SERIAL PRIMARY KEY,
    doc_type       TEXT NOT NULL,        -- 'sql_query', 'om_incident', 'om_case', 'routing_example', 'vendor_kb'
    content        TEXT NOT NULL,        -- full text injected into prompts
    embedding      vector(768),          -- Gemini gemini-embedding-001 output
    metadata       JSONB DEFAULT '{}',   -- {question, sql, site, intent, etc.}
    scope_key      TEXT,                 -- S1: caller scope ('llc1,llc2' sorted-join, '*' = full access); NULL = deliberately global (curated examples)
    source_key     TEXT,                 -- identity of the SOURCE row ('incident:<id>', 'vendor:<name>'); NULL = un-keyed curated rows
    content_sha256 TEXT,                 -- hash of the text behind the stored embedding; unchanged -> skip re-embed
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    updated_at     TIMESTAMPTZ DEFAULT NOW(),
    tsv            tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED
);

-- A FULL unique index, deliberately: ON CONFLICT (doc_type, source_key) needs
-- a real arbiter, and NULL keys never conflict in Postgres.
CREATE UNIQUE INDEX IF NOT EXISTS rag_documents_type_source_key_uidx
    ON rag_documents (doc_type, source_key);

CREATE INDEX IF NOT EXISTS rag_tsv_idx ON rag_documents USING gin (tsv);

CREATE INDEX IF NOT EXISTS rag_emb_hnsw_idx
    ON rag_documents USING hnsw (embedding vector_cosine_ops);

CREATE INDEX IF NOT EXISTS rag_type_idx ON rag_documents (doc_type);

CREATE INDEX IF NOT EXISTS rag_scope_idx ON rag_documents (doc_type, scope_key);

-- System job last-run status (written by Cloud Run jobs + local scheduler)
-- Used by dashboard /api/system/jobs to show Warehouse Rebuild + RAG Index cards.
CREATE TABLE IF NOT EXISTS system_job_status (
    job_name   TEXT PRIMARY KEY,
    last_run   TIMESTAMPTZ NOT NULL,
    status     TEXT NOT NULL DEFAULT 'ok',
    metadata   JSONB NOT NULL DEFAULT '{}'
);

-- ===== DASHBOARD USER PROMPTS (office_manager_db) =============================
-- Per-user quick-prompt pills for the orchestrator chat.

CREATE TABLE IF NOT EXISTS dashboard_user_prompts (
    user_id    INTEGER PRIMARY KEY REFERENCES dashboard_users(id) ON DELETE CASCADE,
    prompts    JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- ============================================================================
-- V2 TABLES — Full-Suite Solar & Storage Platform
-- ============================================================================

-- ===== V2 RBAC ROLES (office_manager_db) ======================================

INSERT INTO dashboard_roles (name, description) VALUES
    ('field_tech', 'Field technician: own work orders, checklists, photo upload'),
    ('investor',   'Read-only investor portal: entitled SPV KPIs, reports')
ON CONFLICT (name) DO NOTHING;

-- ===== V2 STORAGE TABLES (om_db) ==============================================

CREATE TABLE IF NOT EXISTS storage_registry (
    storage_id     SERIAL PRIMARY KEY,
    site_id        INTEGER NOT NULL REFERENCES site_registry(site_id),
    project_co       TEXT NOT NULL,
    nameplate_kw   DOUBLE PRECISION NOT NULL,
    nameplate_kwh  DOUBLE PRECISION NOT NULL,
    chemistry      TEXT,                        -- lfp | nmc | nca
    oem            TEXT,
    model          TEXT,
    install_date   DATE,
    warranty_end   DATE,
    warranty_soh_floor_pct DOUBLE PRECISION DEFAULT 80,
    status         TEXT NOT NULL DEFAULT 'active',  -- active | maintenance | decommissioned
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    updated_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_storage_registry_site ON storage_registry(site_id);
CREATE INDEX IF NOT EXISTS ix_storage_registry_llc  ON storage_registry(project_co);

-- One registry row per asset. sync_portfolios upserts on
-- (project_co, model); without this guard a second registration split
-- telemetry onto one row and warranty metadata onto another, and the
-- storage monitor silently reported against the incomplete one.
CREATE UNIQUE INDEX IF NOT EXISTS ux_storage_registry_llc_model
    ON storage_registry (project_co, model);

CREATE TABLE IF NOT EXISTS bess_daily_summary (
    id                    SERIAL PRIMARY KEY,
    storage_id            INTEGER NOT NULL REFERENCES storage_registry(storage_id),
    report_date           DATE NOT NULL,
    charge_kwh            DOUBLE PRECISION DEFAULT 0,
    discharge_kwh         DOUBLE PRECISION DEFAULT 0,
    round_trip_efficiency DOUBLE PRECISION,
    soh_pct               DOUBLE PRECISION,
    soc_avg_pct           DOUBLE PRECISION,
    soc_min_pct           DOUBLE PRECISION,
    soc_max_pct           DOUBLE PRECISION,
    cycles                DOUBLE PRECISION DEFAULT 0,
    throughput_mwh        DOUBLE PRECISION DEFAULT 0,
    availability_pct      DOUBLE PRECISION,
    max_temp_c            DOUBLE PRECISION,
    peak_shaved_kw        DOUBLE PRECISION DEFAULT 0,
    revenue_usd           DOUBLE PRECISION DEFAULT 0,
    created_at            TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(storage_id, report_date)
);

CREATE TABLE IF NOT EXISTS storage_warranty_status (
    id               SERIAL PRIMARY KEY,
    storage_id       INTEGER NOT NULL REFERENCES storage_registry(storage_id),
    check_date       DATE NOT NULL,
    actual_soh_pct   DOUBLE PRECISION,
    warranted_soh_pct DOUBLE PRECISION,
    breach           BOOLEAN DEFAULT FALSE,
    notes            TEXT,
    created_at       TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_storage_warranty_storage ON storage_warranty_status(storage_id);

-- ===== PHASE 9: PPA PRODUCTION GUARANTEES (om_db) =============================

CREATE TABLE IF NOT EXISTS ppa_production_guarantees (
    guarantee_id     SERIAL PRIMARY KEY,
    project_co         TEXT NOT NULL,
    guarantee_type   TEXT NOT NULL DEFAULT 'annual_kwh',  -- annual_kwh | availability_pct | pr_pct
    guaranteed_value DOUBLE PRECISION NOT NULL,
    measurement      TEXT NOT NULL DEFAULT 'rolling_12mo',-- rolling_12mo | calendar_year
    shortfall_rate   DOUBLE PRECISION DEFAULT 0,          -- $ per kWh shortfall
    guarantee_model  TEXT NOT NULL DEFAULT 'fixed_annual_kwh',
    model_params     JSONB,
    basis            TEXT,
    start_date       DATE,
    end_date         DATE,
    created_at       TIMESTAMPTZ DEFAULT NOW()
);

-- ===== PHASE 10b: GUARANTEE MODELS + WEATHER-ADJUSTED BASELINE (om_db) ========

-- guarantee_model: named guarantee structure ('meor_weather_adjusted', 'fixed_annual_kwh', ...)
-- model_params:    per-model parameters (guarantee_rate, trueup_period_years, remedy, ...)
-- (columns on ppa_production_guarantees, declared in the table above for fresh installs)

CREATE TABLE IF NOT EXISTS guarantee_schedule (
    id             SERIAL PRIMARY KEY,
    guarantee_id   INTEGER NOT NULL REFERENCES ppa_production_guarantees(guarantee_id) ON DELETE CASCADE,
    contract_year  INTEGER NOT NULL,
    guaranteed_kwh DOUBLE PRECISION NOT NULL,
    UNIQUE (guarantee_id, contract_year)
);

CREATE TABLE IF NOT EXISTS weather_adjusted_baseline (
    id              SERIAL PRIMARY KEY,
    project_co        TEXT NOT NULL,
    year            INTEGER NOT NULL,
    month           INTEGER NOT NULL,
    wa_expected_kwh DOUBLE PRECISION NOT NULL,
    source          TEXT DEFAULT 'powertrack',
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (project_co, year, month)
);

-- ===== V2 MONITORING TABLES (om_db) ===========================================

-- Physical-site identity. site_registry is one row per LEGAL ENTITY
-- (project_co UNIQUE) — Fairhaven's four physical sites are one row there — so
-- monitoring bindings need their own grain: one entity can carry mixed
-- platforms across its sites. Seeded from config/local/sites.json (already
-- physical-site grain) by scripts/sync_energy_sources.py.
CREATE TABLE IF NOT EXISTS physical_sites (
    physical_site_id SERIAL PRIMARY KEY,
    site_id          INTEGER NOT NULL REFERENCES site_registry(site_id),  -- legal entity
    name             TEXT NOT NULL,           -- e.g. 'City of Fairhaven - Well House'
    capacity_kw_dc   DOUBLE PRECISION,
    latitude         DOUBLE PRECISION,
    longitude        DOUBLE PRECISION,
    timezone         TEXT,                    -- IANA; replaces ae_lib CDT/PR site sets
    created_at       TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(site_id, name)
);

-- The equipment map: which monitoring platform serves which physical site.
-- Multiple ACTIVE bindings per site are the design (priority 1 = primary
-- feed; role 'crosscheck' = second feed compared against the primary, e.g.
-- Harborview: alsoenergy prio 1 primary + sma prio 2 crosscheck). site_id is
-- the denormalized legal-entity FK for cheap entity-grain joins.
CREATE TABLE IF NOT EXISTS monitoring_sources (
    id               SERIAL PRIMARY KEY,
    site_id          INTEGER NOT NULL REFERENCES site_registry(site_id),
    physical_site_id INTEGER REFERENCES physical_sites(physical_site_id),
    provider         TEXT NOT NULL,              -- alsoenergy | solaredge | enphase | sma | tesla
    external_site_id TEXT,
    credential_ref   TEXT,                       -- secret name in secrets provider
    priority         INTEGER NOT NULL DEFAULT 1, -- 1 = primary feed
    role             TEXT NOT NULL DEFAULT 'primary',  -- primary | crosscheck
    active           BOOLEAN DEFAULT TRUE,
    created_at       TIMESTAMPTZ DEFAULT NOW()
);
-- Existing databases predate the columns above and carry the original
-- UNIQUE(site_id, provider) — one binding per ENTITY per provider, which
-- cannot express one entity with mixed platforms. CREATE TABLE IF NOT EXISTS
-- is a no-op there, so reshape explicitly (idempotent) BEFORE the unique
-- index below, which references the added column.
DO $$
BEGIN
    ALTER TABLE monitoring_sources ADD COLUMN IF NOT EXISTS physical_site_id INTEGER REFERENCES physical_sites(physical_site_id);
    ALTER TABLE monitoring_sources ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE monitoring_sources ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'primary';
    ALTER TABLE monitoring_sources ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW();
    ALTER TABLE monitoring_sources DROP CONSTRAINT IF EXISTS monitoring_sources_site_id_provider_key;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS ux_monitoring_sources_phys_provider
    ON monitoring_sources (physical_site_id, provider);

-- Cross-feed device identity: the SAME physical inverter under each
-- platform's addressing (AE hardwareId, SMA deviceId, SolarEdge serial).
-- Rows for one device share inverter_id — that shared key is what makes
-- per-device cross-checking between feeds possible. inverter_registry's
-- AE-shaped naming (ae_site_name/ae_inverter_name) survives unchanged; a
-- non-AE lookup goes external_device_id -> this table -> inverter_id, never
-- through AE names.
CREATE TABLE IF NOT EXISTS monitoring_devices (
    device_map_id      SERIAL PRIMARY KEY,
    physical_site_id   INTEGER NOT NULL REFERENCES physical_sites(physical_site_id),
    inverter_id        INTEGER REFERENCES inverter_registry(inverter_id),  -- NULL for meters/BESS
    provider           TEXT NOT NULL,
    external_site_id   TEXT NOT NULL,
    external_device_id TEXT NOT NULL,   -- AE hardwareId / SMA deviceId / SE serial
    device_type        TEXT,            -- inverter | meter | bess | other
    rated_kw           DOUBLE PRECISION,
    active             BOOLEAN DEFAULT TRUE,
    created_at         TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(provider, external_device_id)
);

-- Report-only landing zone for second-feed disagreements. The primary
-- feed's value is what lands in inverter_cf_daily REGARDLESS — report,
-- never auto-repair. discrepancy_class 'coverage_gap' (one side None, the
-- other a number) is the AE-datalogger-outage case the second feed exists
-- to catch; 'value_delta' is both sides measured but > tolerance apart.
CREATE TABLE IF NOT EXISTS feed_discrepancy_daily (
    id                 SERIAL PRIMARY KEY,
    physical_site_id   INTEGER REFERENCES physical_sites(physical_site_id),
    inverter_id        INTEGER REFERENCES inverter_registry(inverter_id),
    report_date        DATE NOT NULL,
    discrepancy_class  TEXT NOT NULL,        -- value_delta | coverage_gap
    primary_provider   TEXT NOT NULL,
    primary_kwh        DOUBLE PRECISION,
    secondary_provider TEXT NOT NULL,
    secondary_kwh      DOUBLE PRECISION,
    delta_pct          DOUBLE PRECISION,
    created_at         TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(physical_site_id, report_date)
);

CREATE TABLE IF NOT EXISTS performance_baseline (
    id            SERIAL PRIMARY KEY,
    site_id       INTEGER NOT NULL REFERENCES site_registry(site_id),
    month         INTEGER NOT NULL,
    p50_kwh       DOUBLE PRECISION,
    p90_kwh       DOUBLE PRECISION,
    expected_pr   DOUBLE PRECISION,
    UNIQUE(site_id, month)
);

CREATE TABLE IF NOT EXISTS performance_kpi_daily (
    id                SERIAL PRIMARY KEY,
    site_id           INTEGER NOT NULL REFERENCES site_registry(site_id),
    report_date       DATE NOT NULL,
    actual_kwh        DOUBLE PRECISION,
    expected_kwh      DOUBLE PRECISION,
    performance_ratio DOUBLE PRECISION,
    -- Time-based uptime, sourced from site_uptime_daily. NULL when no uptime
    -- report covers that site-day. Never derive it from actual/expected — that
    -- is performance_ratio, a production measure, and computing it that way
    -- reported 100% availability during real outages.
    availability_pct  DOUBLE PRECISION,
    yield_gap_kwh     DOUBLE PRECISION,
    yield_gap_usd     DOUBLE PRECISION,
    UNIQUE(site_id, report_date)
);

CREATE INDEX IF NOT EXISTS ix_perf_kpi_site_date ON performance_kpi_daily(site_id, report_date);

-- Measured daily uptime from the AlsoEnergy uptime report, parsed by the PPA
-- invoicing pipeline (modules/ppa-invoicing/scripts/2-process-uptime-report.py).
-- Keyed by monitoring site name because the report covers ~27 physical sites
-- while site_registry holds one row per project company; project_co is the join
-- key and is NULL for sites not yet in site-to-llc.json.
CREATE TABLE IF NOT EXISTS site_uptime_daily (
    id              SERIAL PRIMARY KEY,
    monitoring_site TEXT NOT NULL,
    project_co      TEXT,
    report_date     DATE NOT NULL,
    uptime_pct      DOUBLE PRECISION NOT NULL,
    source          TEXT DEFAULT 'ae_uptime_report',
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(monitoring_site, report_date)
);

CREATE INDEX IF NOT EXISTS ix_site_uptime_llc_date ON site_uptime_daily(project_co, report_date);

CREATE TABLE IF NOT EXISTS alert_correlation_log (
    id                      SERIAL PRIMARY KEY,
    ae_site_name            TEXT NOT NULL,
    report_date             DATE NOT NULL,
    inverter_count_affected INTEGER,
    site_inverter_count     INTEGER,
    uniform_drop_pct        DOUBLE PRECISION,
    classification          TEXT NOT NULL,      -- weather_transient | curtailment | genuine_fault | site_outage
    confidence              DOUBLE PRECISION,
    suppressed              BOOLEAN DEFAULT FALSE,
    incident_id             INTEGER,
    basis                   TEXT,
    created_at              TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(ae_site_name, report_date, classification)
);

-- ===== V2 O&M FIELD TABLES (om_db) ============================================

CREATE TABLE IF NOT EXISTS sla_targets (
    sla_id           SERIAL PRIMARY KEY,
    vendor_id        INTEGER REFERENCES vendor_contacts(vendor_id),
    contract_ref     INTEGER,                   -- contracts(contract_id) in office_manager_db
    priority         TEXT NOT NULL DEFAULT 'normal',  -- HIGH_PRIORITY | normal
    response_hours   DOUBLE PRECISION,
    arrival_hours    DOUBLE PRECISION,
    resolution_hours DOUBLE PRECISION,
    created_at       TIMESTAMPTZ DEFAULT NOW()
);

-- Extend incident_tracker with SLA columns
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'incident_tracker' AND column_name = 'sla_response_due'
    ) THEN
        ALTER TABLE incident_tracker ADD COLUMN sla_response_due  TIMESTAMPTZ;
        ALTER TABLE incident_tracker ADD COLUMN sla_resolution_due TIMESTAMPTZ;
        ALTER TABLE incident_tracker ADD COLUMN sla_breached      BOOLEAN DEFAULT FALSE;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS technicians (
    technician_id   SERIAL PRIMARY KEY,
    vendor_id       INTEGER REFERENCES vendor_contacts(vendor_id),
    name            TEXT NOT NULL,
    email           TEXT,
    phone           TEXT,
    skills          JSONB DEFAULT '[]',         -- ['inverter','string','battery','medium_voltage']
    certifications  JSONB DEFAULT '[]',         -- [{name, expires}]
    home_lat        DOUBLE PRECISION,
    home_lon        DOUBLE PRECISION,
    active          BOOLEAN DEFAULT TRUE,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS parts_inventory (
    part_id        SERIAL PRIMARY KEY,
    sku            TEXT,
    name           TEXT NOT NULL,
    category       TEXT,                        -- inverter | module | combiner | bess_module | bos
    qty_on_hand    INTEGER DEFAULT 0,
    reorder_point  INTEGER DEFAULT 0,
    location       TEXT,
    unit_cost      DOUBLE PRECISION,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS equipment_warranty (
    id             SERIAL PRIMARY KEY,
    asset_kind     TEXT NOT NULL,               -- inverter | module | storage | meter
    asset_ref      INTEGER,                     -- inverter_id / storage_id / site_id
    serial_number  TEXT,
    oem            TEXT,
    warranty_start DATE,
    warranty_end   DATE,
    terms_ref      INTEGER,                     -- contracts(contract_id)
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_warranty_end ON equipment_warranty(warranty_end);

CREATE TABLE IF NOT EXISTS pm_templates (
    pm_id          SERIAL PRIMARY KEY,
    name           TEXT NOT NULL,               -- panel wash, IR scan, inverter service, battery check
    applies_to     TEXT,                        -- site | inverter | storage
    cadence_months INTEGER NOT NULL,
    checklist      JSONB,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);
-- Vendor trade a ticket from this template routes to (maps to
-- vendor_contacts.specialty). NULL = the scheduler's historical name rule.
ALTER TABLE pm_templates ADD COLUMN IF NOT EXISTS work_category TEXT;
UPDATE pm_templates SET work_category = CASE
        WHEN starts_with(name, 'Panel Washing') THEN 'Panel Washing'
        ELSE 'Vegetation/Pest Control' END
    WHERE work_category IS NULL;

CREATE TABLE IF NOT EXISTS pm_work_orders (
    pm_wo_id       SERIAL PRIMARY KEY,
    pm_id          INTEGER REFERENCES pm_templates(pm_id),
    site_id        INTEGER REFERENCES site_registry(site_id),
    due_date       DATE NOT NULL,
    status         TEXT DEFAULT 'scheduled',    -- scheduled | dispatched | complete
    completed_at   DATE,
    incident_id    INTEGER REFERENCES incident_tracker(incident_id),
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_pm_wo_due ON pm_work_orders(due_date);
CREATE INDEX IF NOT EXISTS ix_pm_wo_status ON pm_work_orders(status);

-- ===== V2 BILLING / REVENUE TABLES (om_db) ====================================

CREATE TABLE IF NOT EXISTS ppa_rate_schedule (
    rate_id          SERIAL PRIMARY KEY,
    project_co         TEXT NOT NULL,
    effective_date   DATE NOT NULL,
    structure        TEXT NOT NULL DEFAULT 'flat',  -- flat | escalator | tiered | tou | demand
    base_rate_per_kwh DOUBLE PRECISION NOT NULL,
    escalator_pct    DOUBLE PRECISION DEFAULT 0,
    escalator_anniversary TEXT,            -- MM-DD
    tou_periods      JSONB,               -- [{name,start_h,end_h,dow[],rate_per_kwh}]
    tiers            JSONB,               -- [{up_to_kwh, rate_per_kwh}]
    demand_charge_per_kw DOUBLE PRECISION DEFAULT 0,
    floor_rate       DOUBLE PRECISION,
    ceiling_rate     DOUBLE PRECISION,
    notes            TEXT,
    created_at       TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, effective_date)
);

CREATE INDEX IF NOT EXISTS ix_ppa_rate_llc ON ppa_rate_schedule(project_co);

CREATE TABLE IF NOT EXISTS billing_adjustments (
    adj_id        SERIAL PRIMARY KEY,
    project_co      TEXT NOT NULL,
    period        TEXT NOT NULL,            -- YYYY-MM
    adj_type      TEXT NOT NULL,            -- curtailment | deemed_generation | availability | true_up
    kwh_delta     DOUBLE PRECISION DEFAULT 0,
    amount_usd    DOUBLE PRECISION DEFAULT 0,
    basis         TEXT,                     -- contract clause / source
    source_ref    TEXT,                     -- monitoring event / incident id
    approved      BOOLEAN DEFAULT FALSE,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_billing_adj_llc ON billing_adjustments(project_co);

-- ===== D2 Curtailment Events (om_db) =========================================

CREATE TABLE IF NOT EXISTS curtailment_events (
    event_id          SERIAL PRIMARY KEY,
    project_co          TEXT NOT NULL,
    site_id           INTEGER REFERENCES site_registry(site_id),
    start_ts          TIMESTAMPTZ NOT NULL,
    end_ts            TIMESTAMPTZ,
    cause             TEXT,
    lost_kwh          DOUBLE PRECISION DEFAULT 0,
    deemed_revenue_usd DOUBLE PRECISION DEFAULT 0,
    source            TEXT,
    created_at        TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_curtailment_site ON curtailment_events(site_id);
CREATE INDEX IF NOT EXISTS ix_curtailment_start ON curtailment_events(start_ts);
-- One event per site per day per detector — lets the tracker re-scan an
-- overlapping window (needed for late-arriving KPI rows) without duplicating.
CREATE UNIQUE INDEX IF NOT EXISTS uq_curtailment_site_ts_source
    ON curtailment_events(site_id, start_ts, source);

-- ===== D3 Meter True-Up (om_db) ===============================================

CREATE TABLE IF NOT EXISTS meter_trueup (
    trueup_id      SERIAL PRIMARY KEY,
    project_co       TEXT NOT NULL,
    site_id        INTEGER REFERENCES site_registry(site_id),
    period_year    INTEGER NOT NULL,
    period_month   INTEGER NOT NULL,
    logger_kwh     DOUBLE PRECISION DEFAULT 0,
    meter_kwh      DOUBLE PRECISION DEFAULT 0,
    variance_kwh   DOUBLE PRECISION DEFAULT 0,
    variance_pct   DOUBLE PRECISION DEFAULT 0,
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    -- logger_days: calendar days of logger telemetry behind logger_kwh.
    -- variance_* are NULL (unknown, not 0) when the logger has no data or does
    -- not cover the whole month; logger_days says which.
    logger_days    INTEGER,
    UNIQUE(site_id, period_year, period_month)
);
ALTER TABLE meter_trueup ADD COLUMN IF NOT EXISTS logger_days INTEGER;

CREATE INDEX IF NOT EXISTS ix_meter_trueup_llc ON meter_trueup(project_co);

-- ===== V2 STORAGE ECONOMICS TABLES (om_db) ====================================

CREATE TABLE IF NOT EXISTS tariff_schedule (
    tariff_id      SERIAL PRIMARY KEY,
    project_co       TEXT NOT NULL,
    utility        TEXT,
    effective_date DATE NOT NULL,
    season         TEXT,                     -- summer/winter/all
    tou_periods    JSONB NOT NULL DEFAULT '[]',
    demand_charge_per_kw DOUBLE PRECISION DEFAULT 0,
    export_rate_per_kwh  DOUBLE PRECISION DEFAULT 0,
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, effective_date, season)
);

CREATE TABLE IF NOT EXISTS dispatch_recommendation (
    rec_id         SERIAL PRIMARY KEY,
    storage_id     INTEGER NOT NULL REFERENCES storage_registry(storage_id),
    interval_start TIMESTAMPTZ NOT NULL,
    action         TEXT NOT NULL,            -- charge | discharge | hold
    target_soc_pct DOUBLE PRECISION,
    est_value_usd  DOUBLE PRECISION,
    value_stack    JSONB,
    basis          TEXT,
    realized_value_usd DOUBLE PRECISION,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_dispatch_rec_storage ON dispatch_recommendation(storage_id, interval_start);

-- Daily LMP averages per pricing node, for PPA price benchmarking.
-- Replaced the hourly market_price_feed (dropped in migration 0019), whose
-- `hour` column recorded when the agent ran rather than a market hour and whose
-- price was a hardcoded constant. Both averages are kept because a flat 24h
-- mean is the wrong benchmark for solar: CAISO prices trough at midday and peak
-- after sundown, so the flat mean runs ~20-28% above what a PV array captures.
CREATE TABLE IF NOT EXISTS market_price_daily (
    id            SERIAL PRIMARY KEY,
    node          TEXT NOT NULL,                -- ISO pricing node (e.g. DLAP_PGAE-APND)
    price_date    DATE NOT NULL,
    market_run    TEXT NOT NULL DEFAULT 'DAM',  -- DAM | RTM | RTPD
    avg_lmp_flat  DOUBLE PRECISION,             -- plain 24-hour mean $/MWh
    avg_lmp_solar DOUBLE PRECISION,             -- mean over HE8-18 (solar capture proxy)
    min_lmp       DOUBLE PRECISION,
    max_lmp       DOUBLE PRECISION,
    hours_counted INTEGER,                      -- 24 normally; fewer on DST/partial days
    source        TEXT DEFAULT 'caiso_oasis',
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(node, price_date, market_run)
);

CREATE INDEX IF NOT EXISTS ix_market_price_daily_date ON market_price_daily(price_date);

-- C4: Preventive Maintenance Schedule (om_db)
CREATE TABLE IF NOT EXISTS pm_schedule (
    pm_id         SERIAL PRIMARY KEY,
    project_co      TEXT NOT NULL,
    task_name     TEXT NOT NULL,
    frequency     TEXT NOT NULL,             -- monthly | quarterly | semiannual | annual
    next_due      DATE NOT NULL,
    assigned_to   TEXT,
    completed     BOOLEAN DEFAULT FALSE,
    completed_date DATE,
    notes         TEXT,
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    updated_at    TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_pm_next_due ON pm_schedule(next_due);

-- ===== V2 CONTRACTS & BUDGET (office_manager_db) ==============================

CREATE TABLE IF NOT EXISTS contracts (
    contract_id   SERIAL PRIMARY KEY,
    counterparty  TEXT NOT NULL,
    contract_type TEXT NOT NULL,               -- ppa | om | epc | lender | insurer | warranty | land_lease | interconnection
    project_co      TEXT,                        -- null = portfolio-wide
    start_date    DATE,
    end_date      DATE,
    key_dates     JSONB DEFAULT '[]',          -- [{label, date, reminder_days}]
    terms         JSONB DEFAULT '{}',          -- structured clauses
    document_ref  TEXT,                        -- Drive path
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    updated_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_contracts_llc ON contracts(project_co);
CREATE INDEX IF NOT EXISTS ix_contracts_type ON contracts(contract_type);

CREATE TABLE IF NOT EXISTS report_packs (
    id            SERIAL PRIMARY KEY,
    project_co      TEXT NOT NULL,
    pack_type     TEXT NOT NULL,               -- lender | investor | quarterly | annual
    period        TEXT,                        -- YYYY-MM or YYYY
    file_path     TEXT,
    generated_at  TIMESTAMPTZ DEFAULT NOW(),
    generated_by  TEXT,
    notes         TEXT
);

CREATE INDEX IF NOT EXISTS ix_report_packs_llc ON report_packs(project_co);

CREATE TABLE IF NOT EXISTS budget (
    id            SERIAL PRIMARY KEY,
    project_co      TEXT NOT NULL,
    budget_year   INTEGER NOT NULL,
    line_item     TEXT NOT NULL,            -- om | insurance | admin | property_tax | major_maint | debt_service
    period_month  INTEGER,                  -- null = annual
    amount        DOUBLE PRECISION NOT NULL,
    notes         TEXT,
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, budget_year, line_item, period_month)
);

CREATE TABLE IF NOT EXISTS cost_allocation_rules (
    rule_id       SERIAL PRIMARY KEY,
    source_cost_type TEXT NOT NULL,         -- shared_admin / portfolio_insurance / mgmt_fee
    method        TEXT NOT NULL,            -- by_kw | by_site_count | by_revenue | fixed_pct
    weights       JSONB,                    -- {project_co: pct} when method=fixed_pct
    active        BOOLEAN DEFAULT TRUE,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

-- B3 — saved BESS sizing scenarios (office_manager_db)
CREATE TABLE IF NOT EXISTS bess_scenarios (
    id             SERIAL PRIMARY KEY,
    project_co       TEXT,
    name           TEXT NOT NULL,
    inputs         JSONB NOT NULL DEFAULT '{}',
    outputs        JSONB NOT NULL DEFAULT '{}',
    created_by     TEXT,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

-- ===== V2 AP EXTENSIONS (ap_db) ===============================================

CREATE TABLE IF NOT EXISTS po_register (
    po_id          SERIAL PRIMARY KEY,
    po_number      TEXT NOT NULL UNIQUE,
    vendor_name    TEXT,
    project_co       TEXT,
    description    TEXT,
    amount         DOUBLE PRECISION,
    status         TEXT DEFAULT 'open',         -- open | partially_received | closed | cancelled
    created_at     TIMESTAMPTZ DEFAULT NOW(),
    updated_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS po_match (
    id             SERIAL PRIMARY KEY,
    po_id          INTEGER NOT NULL REFERENCES po_register(po_id),
    invoice_id     INTEGER NOT NULL REFERENCES invoices(id),
    match_confidence DOUBLE PRECISION,
    amount_matched DOUBLE PRECISION,
    status         TEXT DEFAULT 'pending',      -- pending | confirmed | disputed
    matched_at     TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS payment_runs (
    id             SERIAL PRIMARY KEY,
    run_date       DATE NOT NULL,
    total_amount   DOUBLE PRECISION,
    invoice_count  INTEGER DEFAULT 0,
    status         TEXT DEFAULT 'draft',        -- draft | approved | sent | cancelled
    approved_by    TEXT,
    created_at     TIMESTAMPTZ DEFAULT NOW()
);

-- ===== V2 WAREHOUSE FACT TABLES (office_manager_db) ===========================

CREATE TABLE IF NOT EXISTS fact_dscr (
    id            SERIAL PRIMARY KEY,
    project_co    TEXT NOT NULL,
    period_year   INTEGER,
    period_month  INTEGER,
    cfads         DOUBLE PRECISION,
    debt_service  DOUBLE PRECISION,
    dscr          DOUBLE PRECISION,
    covenant_min  DOUBLE PRECISION,
    breach        BOOLEAN,
    calculated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS fact_tax_equity (
    id              SERIAL PRIMARY KEY,
    project_co        TEXT NOT NULL,
    investor_name   TEXT,
    structure_type  TEXT,
    investor_alloc  DOUBLE PRECISION,
    sponsor_alloc   DOUBLE PRECISION,
    itc_captured    DOUBLE PRECISION,
    period          TEXT,
    calculated_at   TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS fact_storage (
    id              SERIAL PRIMARY KEY,
    project_co        TEXT NOT NULL,
    report_date     DATE,
    charge_kwh      DOUBLE PRECISION,
    discharge_kwh   DOUBLE PRECISION,
    revenue_usd     DOUBLE PRECISION,
    cycles          DOUBLE PRECISION,
    round_trip_eff  DOUBLE PRECISION,
    calculated_at   TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS fact_budget_variance (
    id            SERIAL PRIMARY KEY,
    project_co      TEXT NOT NULL,
    fiscal_year   INTEGER,
    category      TEXT,
    budget_amount DOUBLE PRECISION,
    actual_amount DOUBLE PRECISION,
    variance      DOUBLE PRECISION,
    variance_pct  DOUBLE PRECISION,
    calculated_at TIMESTAMPTZ DEFAULT NOW()
);


-- ============================================================================
-- FINANCE_DB TABLES (5th database — apply to finance_db)
-- ============================================================================

-- ===== V2 DEBT TABLES (finance_db) ============================================

CREATE TABLE IF NOT EXISTS debt_instruments (
    id                SERIAL PRIMARY KEY,
    project_co          TEXT NOT NULL,
    lender            TEXT NOT NULL,
    facility_type     TEXT NOT NULL DEFAULT 'term_loan',  -- term_loan | revolver | bridge
    principal         DOUBLE PRECISION NOT NULL,
    rate_pct          DOUBLE PRECISION NOT NULL,
    rate_type         TEXT DEFAULT 'fixed',               -- fixed | floating
    index_ref         TEXT,                                -- SOFR | Prime | Treasury
    spread_bps        INTEGER DEFAULT 0,
    maturity_date     DATE,
    payment_frequency TEXT DEFAULT 'monthly',              -- monthly | quarterly | semi_annual
    day_count         TEXT DEFAULT '30/360',               -- 30/360 | actual/365 | actual/360
    status            TEXT DEFAULT 'active',               -- active | repaid | defaulted
    notes_text        TEXT,                                -- canonical column (alembic 0004_asset_terms_reconcile)
    created_at        TIMESTAMPTZ DEFAULT NOW(),
    updated_at        TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_debt_llc ON debt_instruments(project_co);

CREATE TABLE IF NOT EXISTS debt_schedule (
    id                SERIAL PRIMARY KEY,
    instrument_id     INTEGER NOT NULL REFERENCES debt_instruments(id),
    payment_date      DATE NOT NULL,
    beginning_balance DOUBLE PRECISION,
    principal_payment DOUBLE PRECISION,
    interest_payment  DOUBLE PRECISION,
    ending_balance    DOUBLE PRECISION,
    actual_payment    DOUBLE PRECISION,
    paid_date         DATE,
    UNIQUE(instrument_id, payment_date)
);

-- ===== V2 TAX EQUITY TABLES (finance_db) ======================================

CREATE TABLE IF NOT EXISTS tax_equity_partnerships (
    partnership_id              SERIAL PRIMARY KEY,
    project_co                    TEXT NOT NULL,
    investor_name               TEXT,
    sponsor_name                TEXT,
    structure_type              TEXT DEFAULT 'partnership_flip',  -- partnership_flip | sale_leaseback | inverted_lease
    agreement_date              DATE,
    investor_capital_commitment DOUBLE PRECISION DEFAULT 0,
    asset_basis                 DOUBLE PRECISION DEFAULT 0,       -- FMV basis for ITC/MACRS
    investor_share_pct          DOUBLE PRECISION DEFAULT 99,      -- pre-flip
    sponsor_share_pct           DOUBLE PRECISION DEFAULT 1,       -- pre-flip
    itc_pct                     DOUBLE PRECISION DEFAULT 30,      -- federal ITC rate
    post_flip_investor_pct      DOUBLE PRECISION DEFAULT 5,
    post_flip_sponsor_pct       DOUBLE PRECISION DEFAULT 95,
    target_flip_irr_pct         DOUBLE PRECISION,                 -- IRR-based flip target (NULL for time-based)
    target_flip_date            DATE,                             -- time-based flip target
    status                      TEXT DEFAULT 'active',            -- active | flipped | exited
    created_at                  TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co)
);

CREATE INDEX IF NOT EXISTS ix_te_llc ON tax_equity_partnerships(project_co);

CREATE TABLE IF NOT EXISTS te_allocations (
    id                   SERIAL PRIMARY KEY,
    partnership_id       INTEGER NOT NULL REFERENCES tax_equity_partnerships(partnership_id),
    period_year          INTEGER NOT NULL,
    period_month         INTEGER NOT NULL DEFAULT 0,   -- 0 = annual allocation
    cash_dist_sponsor    DOUBLE PRECISION,
    cash_dist_te         DOUBLE PRECISION,
    tax_income_sponsor   DOUBLE PRECISION,
    tax_income_te        DOUBLE PRECISION,
    itc_allocated        DOUBLE PRECISION,
    macrs_depreciation   DOUBLE PRECISION,
    UNIQUE(partnership_id, period_year, period_month)
);

CREATE TABLE IF NOT EXISTS te_capital_accounts (
    id                           SERIAL PRIMARY KEY,
    partnership_id               INTEGER NOT NULL REFERENCES tax_equity_partnerships(partnership_id),
    as_of_date                   DATE NOT NULL,
    partner                      TEXT NOT NULL,            -- sponsor | tax_equity
    capital_balance              DOUBLE PRECISION,
    cumulative_after_tax_irr_pct DOUBLE PRECISION,
    flip_achieved                BOOLEAN DEFAULT FALSE,
    UNIQUE(partnership_id, as_of_date, partner)
);

-- ===== V2 SALE-LEASEBACK TABLES (finance_db) ==================================

CREATE TABLE IF NOT EXISTS sale_leasebacks (
    slb_id               SERIAL PRIMARY KEY,
    ext_id               TEXT UNIQUE,              -- config lease id (stable identity)
    project_co             TEXT NOT NULL,
    site_label           TEXT,
    lessor               TEXT,
    sale_price           DOUBLE PRECISION,
    sale_date            DATE,
    start_date           DATE,
    term_years           DOUBLE PRECISION,
    term_months          INTEGER,
    lease_type           TEXT DEFAULT 'operating', -- operating | finance (ASC 842)
    base_rent_monthly    DOUBLE PRECISION,
    security_deposit     DOUBLE PRECISION,         -- canonical column (alembic 0004_asset_terms_reconcile)
    rent_steps           JSONB DEFAULT '[]',       -- [{step, months, monthly_payment}]
    rent_escalator_pct   DOUBLE PRECISION DEFAULT 0,  -- canonical column (alembic 0004_asset_terms_reconcile)
    ebo_month            INTEGER,                  -- early buyout option month
    ebo_date             DATE,
    ebo_price            DOUBLE PRECISION,
    eol_residual_pct     DOUBLE PRECISION,
    itc_passed_to_lessor BOOLEAN DEFAULT TRUE,
    notes                TEXT,
    note_text            TEXT,                     -- canonical column (alembic 0004_asset_terms_reconcile)
    status               TEXT DEFAULT 'active',    -- active | exercised | expired
    created_at           TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_slb_llc ON sale_leasebacks(project_co);

CREATE TABLE IF NOT EXISTS slb_schedule (
    id                  SERIAL PRIMARY KEY,
    slb_id              INTEGER NOT NULL REFERENCES sale_leasebacks(slb_id),
    period_no           INTEGER NOT NULL,
    due_date            DATE NOT NULL,
    rent_due            DOUBLE PRECISION,
    interest_component  DOUBLE PRECISION DEFAULT 0,
    principal_component DOUBLE PRECISION DEFAULT 0,
    paid                BOOLEAN DEFAULT FALSE,
    paid_date           DATE,
    UNIQUE(slb_id, period_no)
);

-- ===== V2 COVENANT / DSCR TABLES (finance_db) =================================

CREATE TABLE IF NOT EXISTS covenants (
    id                SERIAL PRIMARY KEY,
    -- A covenant is an obligation of the ENTITY, and it can arise from a lease
    -- as readily as from a loan. instrument_id was NOT NULL, so a covenant could
    -- only exist where a debt_instrument did — and an SPV that is
    -- sale-leaseback financed has no instrument at all. Such covenants had
    -- nowhere to live, covenant_min fell back to 0.00, and every DSCR passed.
    -- Exactly one of instrument_id / project_co must be set.
    instrument_id     INTEGER REFERENCES debt_instruments(id),
    project_co        TEXT,
    covenant_type     TEXT NOT NULL,            -- dscr | rent_coverage | ltv | debt_yield | ...
    threshold         DOUBLE PRECISION NOT NULL,
    operator          TEXT DEFAULT '>=',        -- >= | > | <= | <
    measurement_freq  TEXT DEFAULT 'quarterly',  -- monthly | quarterly | semi_annual | annual
    description       TEXT,
    source_document   TEXT,                     -- file + page the threshold came from
    created_at        TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT ck_covenant_owner CHECK (
        (instrument_id IS NOT NULL) OR (project_co IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS dscr_results (
    id              SERIAL PRIMARY KEY,
    project_co        TEXT NOT NULL,
    period_year     INTEGER NOT NULL,
    period_month    INTEGER NOT NULL,
    cfads           DOUBLE PRECISION,           -- cash flow available for debt service
    debt_service    DOUBLE PRECISION,           -- debt P&I + sale-leaseback rent
    dscr            DOUBLE PRECISION,
    covenant_min    DOUBLE PRECISION,           -- tightest required DSCR
    breach          BOOLEAN,
    -- The covenant that set covenant_min, and whether this result is
    -- INDICATIVE rather than a binding breach. A covenant carries its own test
    -- frequency and the monitor runs monthly, so a monthly reading below a
    -- threshold tested less often is a warning to investigate,
    -- never itself a breach to report to a lender.
    measurement_freq  TEXT,                     -- monthly | quarterly | semi_annual | annual
    indicative        BOOLEAN,
    calculated_at   TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, period_year, period_month)
);
ALTER TABLE dscr_results ADD COLUMN IF NOT EXISTS measurement_freq TEXT;
ALTER TABLE dscr_results ADD COLUMN IF NOT EXISTS indicative BOOLEAN;

-- ===== V2 RESERVE TABLES (finance_db) =========================================

CREATE TABLE IF NOT EXISTS reserve_accounts (
    id              SERIAL PRIMARY KEY,
    project_co        TEXT NOT NULL,
    instrument_id   INTEGER REFERENCES debt_instruments(id),
    reserve_type    TEXT NOT NULL,              -- dsra | lc | m_and_a | tax
    target_balance  DOUBLE PRECISION,
    current_balance DOUBLE PRECISION,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_reserve_llc ON reserve_accounts(project_co);

CREATE TABLE IF NOT EXISTS reserve_balances (
    id              SERIAL PRIMARY KEY,
    reserve_id      INTEGER NOT NULL REFERENCES reserve_accounts(id),
    as_of_date      DATE NOT NULL,
    balance         DOUBLE PRECISION,
    contribution    DOUBLE PRECISION DEFAULT 0,
    withdrawal      DOUBLE PRECISION DEFAULT 0,
    interest_earned DOUBLE PRECISION DEFAULT 0,
    UNIQUE(reserve_id, as_of_date)
);

-- ===== V2 REC / TAX TABLES (finance_db) =======================================

CREATE TABLE IF NOT EXISTS rec_ledger (
    id              SERIAL PRIMARY KEY,
    project_co        TEXT NOT NULL,
    vintage_month   TEXT,                       -- YYYY-MM
    mwh_generated   DOUBLE PRECISION,
    rec_type        TEXT DEFAULT 'rec',          -- rec | srec
    certificates    DOUBLE PRECISION DEFAULT 0,
    status          TEXT DEFAULT 'pending',      -- pending | issued | sold | retired
    price_per_cert  DOUBLE PRECISION,
    proceeds_usd    DOUBLE PRECISION DEFAULT 0,
    registry_ref    TEXT,                        -- WREGIS / PJM-GATS id
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, vintage_month, rec_type)
);

CREATE TABLE IF NOT EXISTS depreciation_schedule (
    dep_id       SERIAL PRIMARY KEY,
    project_co     TEXT NOT NULL,
    asset_type   TEXT NOT NULL,              -- macrs_5yr | macrs_7yr | sl | itc_basis
    basis_amount DOUBLE PRECISION NOT NULL,
    year         INTEGER NOT NULL,
    dep_expense  DOUBLE PRECISION,
    accumulated  DOUBLE PRECISION,
    created_at   TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, asset_type, year)
);

-- G2: Environmental Assets (REC/SREC/ITC/MACRS) — finance_db
CREATE TABLE IF NOT EXISTS environmental_assets (
    asset_id     SERIAL PRIMARY KEY,
    project_co     TEXT NOT NULL,
    asset_type   TEXT NOT NULL,              -- rec | srec | itc | macrs
    vintage_year INTEGER NOT NULL,
    quantity     DOUBLE PRECISION,           -- MWh for REC, $ for ITC/MACRS
    unit_price   DOUBLE PRECISION,
    status       TEXT DEFAULT 'pending',     -- pending | certified | sold | claimed
    registry     TEXT,                       -- WREGIS | PJM-GATS | etc.
    retirement_date DATE,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);
-- One row per (entity, asset type, vintage). The REC tracker re-runs every
-- month with ON CONFLICT DO NOTHING; with no unique index that clause never
-- fired and each run inserted another identical row.
CREATE UNIQUE INDEX IF NOT EXISTS uq_environmental_assets_vintage
    ON environmental_assets(project_co, asset_type, vintage_year);

-- ===== V2 INVESTOR PORTAL (office_manager_db) =================================

CREATE TABLE IF NOT EXISTS investor_entitlements (
    user_id  INTEGER NOT NULL REFERENCES dashboard_users(id) ON DELETE CASCADE,
    project_co TEXT NOT NULL,
    PRIMARY KEY (user_id, project_co)
);

-- ===== PHASE 8: PER-PORTFOLIO USER ROLES (office_manager_db) ==================
-- Replaces Phase 7's user_portfolios. Global 'admin' in dashboard_user_roles is
-- the platform tier; every other grant is portfolio-scoped here.

CREATE TABLE IF NOT EXISTS user_portfolio_roles (
    user_id              INTEGER NOT NULL REFERENCES dashboard_users(id) ON DELETE CASCADE,
    portfolio_config_id  TEXT NOT NULL,       -- matches portfolios.config_id ('port_1')
    role_name            TEXT NOT NULL,       -- finance | field_ops | analyst | admin
    granted_by           TEXT,
    created_at           TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (user_id, portfolio_config_id, role_name)
);

-- ===== V2 DASHBOARD USAGE (office_manager_db) =================================

CREATE TABLE IF NOT EXISTS dashboard_usage (
    id           BIGSERIAL PRIMARY KEY,
    occurred_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor_hash   TEXT,           -- salted SHA-256 of the IAP email; never the email
    method       TEXT NOT NULL,
    path         TEXT NOT NULL,  -- normalised: numeric ids collapsed to <id>
    tab          TEXT,           -- dashboard tab inferred from the path, when known
    status       INTEGER NOT NULL,
    duration_ms  INTEGER,
    is_error     BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS dashboard_usage_time_idx  ON dashboard_usage (occurred_at DESC);
CREATE INDEX IF NOT EXISTS dashboard_usage_path_idx  ON dashboard_usage (path, status);
CREATE INDEX IF NOT EXISTS dashboard_usage_actor_idx ON dashboard_usage (actor_hash, occurred_at DESC);

-- ===== V2 INSPECTION FINDINGS (om_db — deferred G4 scaffold) ==================

CREATE TABLE IF NOT EXISTS inspection_findings (
    id              SERIAL PRIMARY KEY,
    site_id         INTEGER REFERENCES site_registry(site_id),
    inspection_date DATE,
    source          TEXT,
    anomaly_type    TEXT,
    severity        TEXT,
    equipment_ref   INTEGER,
    est_loss_usd    DOUBLE PRECISION,
    image_ref       TEXT,
    raw             JSONB,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- ===== V2 WEATHER DAILY (om_db — deferred A4 scaffold) ========================

CREATE TABLE IF NOT EXISTS weather_daily (
    id          SERIAL PRIMARY KEY,
    site_id     INTEGER REFERENCES site_registry(site_id),
    report_date DATE NOT NULL,
    ghi_wh_m2   DOUBLE PRECISION,
    poa_wh_m2   DOUBLE PRECISION,
    temp_avg_c  DOUBLE PRECISION,
    source      TEXT,
    UNIQUE(site_id, report_date)
);

-- ===== V2 AS-BUILT DOCUMENTS (om_db — deferred A5 scaffold) ===================

CREATE TABLE IF NOT EXISTS as_built_documents (
    id            SERIAL PRIMARY KEY,
    asset_kind    TEXT NOT NULL,
    asset_ref     INTEGER,
    doc_type      TEXT,                         -- cad | datasheet | warranty | commissioning | photo
    drive_path    TEXT,
    uploaded_at   TIMESTAMPTZ DEFAULT NOW()
);

-- ===== V2 CLAIMS (office_manager_db — deferred G3 scaffold) ===================

CREATE TABLE IF NOT EXISTS claims (
    claim_id        SERIAL PRIMARY KEY,
    claim_type      TEXT NOT NULL,              -- insurance | warranty | performance_guarantee
    project_co        TEXT,
    asset_kind      TEXT,
    asset_ref       INTEGER,
    counterparty    TEXT,
    incident_id     INTEGER,
    contract_ref    INTEGER REFERENCES contracts(contract_id),
    amount_claimed  DOUBLE PRECISION,
    amount_recovered DOUBLE PRECISION DEFAULT 0,
    status          TEXT DEFAULT 'open',        -- open | submitted | approved | denied | recovered
    package_ref     TEXT,
    opened_at       TIMESTAMPTZ DEFAULT NOW(),
    closed_at       TIMESTAMPTZ
);

-- ===== ASSET TERMS AI INGESTION (office_manager_db) ==========================

CREATE TABLE IF NOT EXISTS asset_terms_documents (
    id            SERIAL PRIMARY KEY,
    project_co    TEXT NOT NULL,
    category      TEXT NOT NULL,                 -- ppa | lease | financing
    source        TEXT NOT NULL DEFAULT 'drive', -- drive | upload
    filename      TEXT NOT NULL,
    mime_type     TEXT,
    size_bytes    BIGINT,
    sha256        TEXT,
    stored_path   TEXT,                          -- provider-relative (Drive)
    drive_id      TEXT,
    page_count    INTEGER,
    doc_type      TEXT,
    status        TEXT NOT NULL DEFAULT 'uploaded',
    error_msg     TEXT,
    uploaded_by   TEXT,
    uploaded_at   TIMESTAMPTZ DEFAULT NOW(),
    reviewed_at   TIMESTAMPTZ,
    applied_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_terms_doc_co_status ON asset_terms_documents(project_co, status);
CREATE INDEX IF NOT EXISTS ix_terms_doc_sha ON asset_terms_documents(sha256);

CREATE TABLE IF NOT EXISTS asset_terms_extractions (
    id             SERIAL PRIMARY KEY,
    document_id    INTEGER NOT NULL REFERENCES asset_terms_documents(id) ON DELETE CASCADE,
    extractor      TEXT NOT NULL,
    model          TEXT,
    pass_no        INTEGER NOT NULL DEFAULT 1,
    raw_json       TEXT,
    field_count    INTEGER,
    avg_confidence DOUBLE PRECISION,
    conflicts      INTEGER DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'extracting',
    created_at     TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_terms_ext_doc ON asset_terms_extractions(document_id);

CREATE TABLE IF NOT EXISTS asset_terms_field_proposals (
    id             SERIAL PRIMARY KEY,
    document_id    INTEGER NOT NULL REFERENCES asset_terms_documents(id) ON DELETE CASCADE,
    extraction_id  INTEGER REFERENCES asset_terms_extractions(id) ON DELETE SET NULL,
    project_co     TEXT NOT NULL,
    section        TEXT NOT NULL,
    target_table   TEXT NOT NULL,
    target_key     TEXT NOT NULL,
    field_name     TEXT NOT NULL,
    proposed_value TEXT,
    current_value  TEXT,
    confidence     DOUBLE PRECISION,
    page_ref       TEXT,
    source_quote   TEXT,
    status         TEXT NOT NULL DEFAULT 'pending',
    reviewed_by    TEXT,
    reviewed_at    TIMESTAMPTZ,
    applied_at     TIMESTAMPTZ,
    notes          TEXT
);
CREATE INDEX IF NOT EXISTS ix_terms_prop_co_status ON asset_terms_field_proposals(project_co, status);
CREATE INDEX IF NOT EXISTS ix_terms_prop_doc ON asset_terms_field_proposals(document_id);
