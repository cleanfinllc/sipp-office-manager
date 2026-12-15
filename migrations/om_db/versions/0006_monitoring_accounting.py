"""Wave 6 (om_db): market price feed, PM templates, PM work orders.

Revision ID: 0006_monitoring_accounting
Revises: 0005_om_field_storage_econ

Completes the om_db migration tree. market_price_feed supports BESS dispatch
valuation; pm_templates + pm_work_orders are the spec PM data model (pm_schedule
is the denormalized operational view used by the pm_scheduler runner and
dashboard; both coexist).
"""
revision = "0006_monitoring_accounting"
down_revision = "0005_om_field_storage_econ"

from alembic import op


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS market_price_feed (
            id           SERIAL PRIMARY KEY,
            node         TEXT NOT NULL,
            price_date   DATE NOT NULL,
            hour         INTEGER NOT NULL,
            lmp_realtime DOUBLE PRECISION,
            lmp_dayahead DOUBLE PRECISION,
            source       TEXT,
            created_at   TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(node, price_date, hour)
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS pm_templates (
            pm_id          SERIAL PRIMARY KEY,
            name           TEXT NOT NULL,
            applies_to     TEXT,
            cadence_months INTEGER NOT NULL,
            checklist      JSONB,
            created_at     TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS pm_work_orders (
            pm_wo_id    SERIAL PRIMARY KEY,
            pm_id       INTEGER REFERENCES pm_templates(pm_id),
            site_id     INTEGER REFERENCES site_registry(site_id),
            due_date    DATE NOT NULL,
            status      TEXT DEFAULT 'scheduled',
            completed_at DATE,
            incident_id INTEGER REFERENCES incident_tracker(incident_id),
            created_at  TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_pm_wo_due    ON pm_work_orders(due_date)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_pm_wo_status ON pm_work_orders(status)")


def downgrade() -> None:
    for t in ["pm_work_orders", "pm_templates", "market_price_feed"]:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
