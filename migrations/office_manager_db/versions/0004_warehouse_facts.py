"""V2 warehouse fact tables (office_manager_db): fact_dscr, fact_tax_equity, fact_storage, fact_budget_variance.

Revision ID: 0004_warehouse_facts
Revises: 0003_v2_admin
Create Date: 2026-06-09

Materialized snapshots populated by WarehouseBuilder.build(). The source data
lives in finance_db (DSCR, tax-equity) and om_db (BESS daily), but the
aggregated facts land here so DuckDB analyst queries can join across all
warehouse tables without touching the operational DBs.
"""
from __future__ import annotations

revision = "0004_warehouse_facts"
down_revision = "0003_v2_admin"
branch_labels = None
depends_on = None

from alembic import op


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_dscr (
            id            SERIAL PRIMARY KEY,
            llc_name      TEXT NOT NULL,
            period_start  DATE,
            period_end    DATE,
            cfads         DOUBLE PRECISION,
            debt_service  DOUBLE PRECISION,
            dscr          DOUBLE PRECISION,
            pass          BOOLEAN,
            calculated_at TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_tax_equity (
            id             SERIAL PRIMARY KEY,
            llc_name       TEXT NOT NULL,
            investor_name  TEXT,
            structure_type TEXT,
            investor_alloc DOUBLE PRECISION,
            sponsor_alloc  DOUBLE PRECISION,
            itc_captured   DOUBLE PRECISION,
            period         TEXT,
            calculated_at  TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_storage (
            id             SERIAL PRIMARY KEY,
            llc_name       TEXT NOT NULL,
            report_date    DATE,
            charge_kwh     DOUBLE PRECISION,
            discharge_kwh  DOUBLE PRECISION,
            revenue_usd    DOUBLE PRECISION,
            cycles         DOUBLE PRECISION,
            round_trip_eff DOUBLE PRECISION,
            calculated_at  TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS fact_budget_variance (
            id            SERIAL PRIMARY KEY,
            llc_name      TEXT NOT NULL,
            fiscal_year   INTEGER,
            category      TEXT,
            budget_amount DOUBLE PRECISION,
            actual_amount DOUBLE PRECISION,
            variance      DOUBLE PRECISION,
            variance_pct  DOUBLE PRECISION,
            calculated_at TIMESTAMPTZ DEFAULT NOW()
        )
    """)


def downgrade() -> None:
    for t in ["fact_budget_variance", "fact_storage", "fact_tax_equity", "fact_dscr"]:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
