"""feed_discrepancy_daily becomes SITE-level — no second feed serves per-inverter energy.

Revision ID: 0024_feed_discrepancy_site_level
Revises: 0023_energy_equipment_map

The per-inverter comparison the table was originally shaped for cannot be
served: SolarEdge's monitoring API has no per-inverter daily-energy endpoint
(per-inverter telemetry returns empty, verified live 2026-08-13), so the two
feeds are compared at SITE level. The row key moves from inverter_id to
physical_site_id; inverter_id stays as nullable, informational for a future
per-inverter feed (e.g. SMA). The table holds zero rows, so dropping the old
unique key is safe.

Additive-and-idempotent, mirrored verbatim in db/schema_om_db.sql and
db/schema_postgres.sql (all three halves must stay equivalent — the 0022
lesson).
"""
from alembic import op

revision = "0024_feed_discrepancy_site_level"
down_revision = "0023_energy_equipment_map"
branch_labels = None
depends_on = None

_SQL = """
ALTER TABLE feed_discrepancy_daily DROP CONSTRAINT IF EXISTS feed_discrepancy_daily_inverter_id_report_date_key;
ALTER TABLE feed_discrepancy_daily ADD COLUMN IF NOT EXISTS physical_site_id INTEGER REFERENCES physical_sites(physical_site_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_feed_discrepancy_phys_date
    ON feed_discrepancy_daily (physical_site_id, report_date);
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute(
        "DROP INDEX IF EXISTS ux_feed_discrepancy_phys_date;"
        "ALTER TABLE feed_discrepancy_daily DROP COLUMN IF EXISTS physical_site_id;"
        "ALTER TABLE feed_discrepancy_daily ADD CONSTRAINT "
        "feed_discrepancy_daily_inverter_id_report_date_key "
        "UNIQUE (inverter_id, report_date);"
    )
