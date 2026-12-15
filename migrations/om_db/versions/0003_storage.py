"""Wave 2 (om_db): storage assets, monitoring KPIs, alert quality.

Revision ID: 0003_storage
Revises: 0001_om_baseline
Create Date: 2026-06-09

Tables created here (all om_db-owned, no duplicates elsewhere):
  storage_registry, bess_daily_summary, storage_warranty_status
  monitoring_sources, performance_baseline, performance_kpi_daily,
  alert_correlation_log
"""
from __future__ import annotations

revision = "0003_storage"
down_revision = "0001_om_baseline"
branch_labels = None
depends_on = None

from alembic import op


def upgrade() -> None:
    # ── Storage asset tables ───────────────────────────────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS storage_registry (
            storage_id     SERIAL PRIMARY KEY,
            site_id        INTEGER NOT NULL REFERENCES site_registry(site_id),
            llc_name       TEXT NOT NULL,
            nameplate_kw   DOUBLE PRECISION NOT NULL,
            nameplate_kwh  DOUBLE PRECISION NOT NULL,
            chemistry      TEXT,
            oem            TEXT,
            model          TEXT,
            install_date   DATE,
            warranty_end   DATE,
            status         TEXT NOT NULL DEFAULT 'active',
            created_at     TIMESTAMPTZ DEFAULT NOW(),
            updated_at     TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_storage_registry_site ON storage_registry(site_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_storage_registry_llc  ON storage_registry(llc_name)")

    op.execute("""
        CREATE TABLE IF NOT EXISTS bess_daily_summary (
            id                    SERIAL PRIMARY KEY,
            storage_id            INTEGER NOT NULL REFERENCES storage_registry(storage_id),
            report_date           DATE NOT NULL,
            charge_kwh            DOUBLE PRECISION DEFAULT 0,
            discharge_kwh         DOUBLE PRECISION DEFAULT 0,
            round_trip_efficiency DOUBLE PRECISION,
            cycles                DOUBLE PRECISION DEFAULT 0,
            peak_shaved_kw        DOUBLE PRECISION DEFAULT 0,
            revenue_usd           DOUBLE PRECISION DEFAULT 0,
            created_at            TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(storage_id, report_date)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS storage_warranty_status (
            id                SERIAL PRIMARY KEY,
            storage_id        INTEGER NOT NULL REFERENCES storage_registry(storage_id),
            check_date        DATE NOT NULL,
            actual_soh_pct    DOUBLE PRECISION,
            warranted_soh_pct DOUBLE PRECISION,
            breach            BOOLEAN DEFAULT FALSE,
            notes             TEXT,
            created_at        TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_storage_warranty_storage ON storage_warranty_status(storage_id)")

    # ── Monitoring tables ──────────────────────────────────────────────────────
    op.execute("""
        CREATE TABLE IF NOT EXISTS monitoring_sources (
            id               SERIAL PRIMARY KEY,
            site_id          INTEGER NOT NULL REFERENCES site_registry(site_id),
            provider         TEXT NOT NULL,
            external_site_id TEXT,
            credential_ref   TEXT,
            active           BOOLEAN DEFAULT TRUE,
            UNIQUE(site_id, provider)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS performance_baseline (
            id          SERIAL PRIMARY KEY,
            site_id     INTEGER NOT NULL REFERENCES site_registry(site_id),
            month       INTEGER NOT NULL,
            p50_kwh     DOUBLE PRECISION,
            p90_kwh     DOUBLE PRECISION,
            expected_pr DOUBLE PRECISION,
            UNIQUE(site_id, month)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS performance_kpi_daily (
            id                SERIAL PRIMARY KEY,
            site_id           INTEGER NOT NULL REFERENCES site_registry(site_id),
            report_date       DATE NOT NULL,
            actual_kwh        DOUBLE PRECISION,
            expected_kwh      DOUBLE PRECISION,
            performance_ratio DOUBLE PRECISION,
            availability_pct  DOUBLE PRECISION,
            yield_gap_kwh     DOUBLE PRECISION,
            yield_gap_usd     DOUBLE PRECISION,
            UNIQUE(site_id, report_date)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_perf_kpi_site_date ON performance_kpi_daily(site_id, report_date)")

    op.execute("""
        CREATE TABLE IF NOT EXISTS alert_correlation_log (
            id                      SERIAL PRIMARY KEY,
            ae_site_name            TEXT NOT NULL,
            report_date             DATE NOT NULL,
            inverter_count_affected INTEGER,
            site_inverter_count     INTEGER,
            uniform_drop_pct        DOUBLE PRECISION,
            classification          TEXT NOT NULL,
            confidence              DOUBLE PRECISION,
            suppressed              BOOLEAN DEFAULT FALSE,
            incident_id             INTEGER,
            basis                   TEXT,
            created_at              TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(ae_site_name, report_date, classification)
        )
    """)


def downgrade() -> None:
    for t in [
        "alert_correlation_log", "performance_kpi_daily", "performance_baseline",
        "monitoring_sources", "storage_warranty_status", "bess_daily_summary",
        "storage_registry",
    ]:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
