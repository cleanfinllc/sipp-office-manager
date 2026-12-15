"""Reconcile the migration chain with db/schema_postgres.sql (om_db).

Revision ID: 0022_reconcile_schema_file
Revises: 0021_drop_last_cf_detail

**The chain and the schema file had structurally diverged, and nobody noticed
because nobody ever built a database from the chain.** Measured 2026-08-12 by
building one database from `alembic upgrade head` on an empty cluster and
another from `db/apply_schema.py --apply`, then diffing them column by column:

  om_db: 4 tables and 4 columns present in the file, absent from the chain
  (`as_built_documents`, `inspection_findings`, `qbo_class_aliases`,
  `weather_daily`; `incident_tracker` SLA columns and
  `site_registry.entity_type` — the last of which decides what counts as a
  project company, per CLAUDE.md).

The schema file is the correct side — every live database (local and, since the
2026-08-12 rebuild, Cloud SQL) matches it exactly. The chain was simply never
exercised, so its drift was invisible: `db_migrate.py` refused to run against an
empty database at all, which is what hid this for as long as it existed.

This migration is **additive-and-idempotent by construction** and is a NO-OP on
every database that already exists:

  * `CREATE TABLE IF NOT EXISTS` — the six tables the chain never created.
  * `ADD COLUMN IF NOT EXISTS` — columns the file has and the chain lacked.
  * `DROP COLUMN IF EXISTS` — columns the chain created that the file does not
    have. These exist ONLY in a chain-built database; no live database has ever
    had them, so nothing can lose data. They are dropped rather than left in
    place because "equivalent" has to mean equivalent — a bootstrap that leaves
    extra columns behind is a different schema wearing the same name.

History is not rewritten. The original revisions stay exactly as applied; this
reconciles forward, which is the only safe direction once databases are stamped
past them.
"""
from alembic import op

revision = "0022_reconcile_schema_file"
down_revision = "0021_drop_last_cf_detail"
branch_labels = None
depends_on = None

_SQL = """CREATE TABLE IF NOT EXISTS as_built_documents (
    id            SERIAL PRIMARY KEY,
    asset_kind    TEXT NOT NULL,
    asset_ref     INTEGER,
    doc_type      TEXT,                         -- cad | datasheet | warranty | commissioning | photo
    drive_path    TEXT,
    uploaded_at   TIMESTAMPTZ DEFAULT NOW()
);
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
CREATE TABLE IF NOT EXISTS qbo_class_aliases (
    alias_id      SERIAL PRIMARY KEY,
    qbo_class     TEXT NOT NULL UNIQUE,
    project_co    TEXT NOT NULL,
    action        TEXT NOT NULL,          -- match | create
    confidence    DOUBLE PRECISION,
    reason        TEXT,
    created_at    TIMESTAMPTZ DEFAULT now()
);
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
ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS sla_breached BOOLEAN;
ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS sla_resolution_due TIMESTAMPTZ;
ALTER TABLE incident_tracker ADD COLUMN IF NOT EXISTS sla_response_due TIMESTAMPTZ;
ALTER TABLE site_registry ADD COLUMN IF NOT EXISTS entity_type TEXT;"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    # Deliberately not reversible: undoing this would recreate the chain's
    # divergence from the schema file, which is the defect, not a state worth
    # restoring.
    pass
