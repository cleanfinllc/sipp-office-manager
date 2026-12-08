"""V2 admin tables (office_manager_db): contracts, budget, cost_allocation_rules, report_packs.

Revision ID: 0003_v2_admin
Revises: 0002_bess_scenarios
Create Date: 2026-06-09

These tables were previously mis-placed in om_db migration 0004; they are
office_manager_db-owned per the spec (data_analyst alias = office_manager,
code uses get_connection("office_manager")).
"""
from __future__ import annotations

revision = "0003_v2_admin"
down_revision = "0002_bess_scenarios"
branch_labels = None
depends_on = None

from alembic import op


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS contracts (
            contract_id   SERIAL PRIMARY KEY,
            counterparty  TEXT NOT NULL,
            contract_type TEXT NOT NULL,
            llc_name      TEXT,
            start_date    DATE,
            end_date      DATE,
            key_dates     JSONB DEFAULT '[]',
            terms         JSONB DEFAULT '{}',
            document_ref  TEXT,
            created_at    TIMESTAMPTZ DEFAULT NOW(),
            updated_at    TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_contracts_llc  ON contracts(llc_name)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_contracts_type ON contracts(contract_type)")

    op.execute("""
        CREATE TABLE IF NOT EXISTS report_packs (
            id           SERIAL PRIMARY KEY,
            llc_name     TEXT NOT NULL,
            pack_type    TEXT NOT NULL,
            period       TEXT,
            file_path    TEXT,
            generated_at TIMESTAMPTZ DEFAULT NOW(),
            generated_by TEXT,
            notes        TEXT
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_report_packs_llc ON report_packs(llc_name)")

    op.execute("""
        CREATE TABLE IF NOT EXISTS budget (
            id           SERIAL PRIMARY KEY,
            llc_name     TEXT NOT NULL,
            budget_year  INTEGER NOT NULL,
            line_item    TEXT NOT NULL,
            period_month INTEGER,
            amount       DOUBLE PRECISION NOT NULL,
            notes        TEXT,
            created_at   TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(llc_name, budget_year, line_item, period_month)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS cost_allocation_rules (
            rule_id          SERIAL PRIMARY KEY,
            source_cost_type TEXT NOT NULL,
            method           TEXT NOT NULL,
            weights          JSONB,
            active           BOOLEAN DEFAULT TRUE,
            created_at       TIMESTAMPTZ DEFAULT NOW()
        )
    """)


def downgrade() -> None:
    for t in ["cost_allocation_rules", "budget", "report_packs", "contracts"]:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
