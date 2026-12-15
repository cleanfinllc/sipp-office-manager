"""Energy-data equipment map: physical sites, multi-feed bindings, device identity.

Revision ID: 0023_energy_equipment_map
Revises: 0022_reconcile_schema_file

The monitoring-provider layer routes drivers per PHYSICAL site, and
site_registry is one row per LEGAL ENTITY (project_co UNIQUE — Fairhaven's four
physical sites are one row), so the equipment map gets its own grain:

  * physical_sites — physical-site identity under an entity row, seeded from
    config/local/sites.json (already physical grain).
  * monitoring_sources — reshaped from one-binding-per-entity to prioritized
    multi-feed bindings per physical site (priority 1 = primary; role
    'crosscheck' = second feed, e.g. Harborview alsoenergy+sma). The original
    UNIQUE(site_id, provider) is dropped; uniqueness moves to
    (physical_site_id, provider). The table had ZERO readers/writers before
    this work, so the reshape orphans nothing.
  * monitoring_devices — the same physical inverter under each platform's
    addressing (AE hardwareId / SMA deviceId / SE serial), sharing
    inverter_id so feeds can be compared per device.
  * feed_discrepancy_daily — report-only landing zone for second-feed
    disagreements (report, never auto-repair).

Additive-and-idempotent, mirrored verbatim in db/schema_postgres.sql (both
halves are required: the schema file for file-built DBs, this revision so a
chain-built DB stays equivalent — the 0022 lesson).
"""
from alembic import op

revision = "0023_energy_equipment_map"
down_revision = "0022_reconcile_schema_file"
branch_labels = None
depends_on = None

_SQL = """CREATE TABLE IF NOT EXISTS physical_sites (
    physical_site_id SERIAL PRIMARY KEY,
    site_id          INTEGER NOT NULL REFERENCES site_registry(site_id),
    name             TEXT NOT NULL,
    capacity_kw_dc   DOUBLE PRECISION,
    latitude         DOUBLE PRECISION,
    longitude        DOUBLE PRECISION,
    timezone         TEXT,
    created_at       TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(site_id, name)
);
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
CREATE TABLE IF NOT EXISTS monitoring_devices (
    device_map_id      SERIAL PRIMARY KEY,
    physical_site_id   INTEGER NOT NULL REFERENCES physical_sites(physical_site_id),
    inverter_id        INTEGER REFERENCES inverter_registry(inverter_id),
    provider           TEXT NOT NULL,
    external_site_id   TEXT NOT NULL,
    external_device_id TEXT NOT NULL,
    device_type        TEXT,
    rated_kw           DOUBLE PRECISION,
    active             BOOLEAN DEFAULT TRUE,
    created_at         TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(provider, external_device_id)
);
CREATE TABLE IF NOT EXISTS feed_discrepancy_daily (
    id                 SERIAL PRIMARY KEY,
    inverter_id        INTEGER REFERENCES inverter_registry(inverter_id),
    report_date        DATE NOT NULL,
    discrepancy_class  TEXT NOT NULL,
    primary_provider   TEXT NOT NULL,
    primary_kwh        DOUBLE PRECISION,
    secondary_provider TEXT NOT NULL,
    secondary_kwh      DOUBLE PRECISION,
    delta_pct          DOUBLE PRECISION,
    created_at         TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(inverter_id, report_date)
);"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute(
        "DROP TABLE IF EXISTS feed_discrepancy_daily;"
        "DROP TABLE IF EXISTS monitoring_devices;"
        "DROP INDEX IF EXISTS ux_monitoring_sources_phys_provider;"
        "ALTER TABLE monitoring_sources DROP COLUMN IF EXISTS physical_site_id;"
        "ALTER TABLE monitoring_sources DROP COLUMN IF EXISTS priority;"
        "ALTER TABLE monitoring_sources DROP COLUMN IF EXISTS role;"
        "DROP TABLE IF EXISTS physical_sites;"
    )
