"""Reconcile the migration chain with db/schema_postgres.sql (office_manager_db).

Revision ID: 0012_reconcile_schema_file
Revises: 0011_routing_log_drop_ollama

**The chain and the schema file had structurally diverged, and nobody noticed
because nobody ever built a database from the chain.** Measured 2026-08-12 by
building one database from `alembic upgrade head` on an empty cluster and
another from `db/apply_schema.py --apply`, then diffing them column by column:

  office_manager_db: 2 tables (`claims`, `investor_entitlements`), 7 columns
  added and 3 removed. `fact_dscr` had a genuinely different shape on each
  side — the chain built period_start/period_end/pass, the file declares
  period_month/period_year/breach/covenant_min.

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

revision = "0012_reconcile_schema_file"
down_revision = "0011_routing_log_drop_ollama"
branch_labels = None
depends_on = None

_SQL = """CREATE TABLE IF NOT EXISTS claims (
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
CREATE TABLE IF NOT EXISTS investor_entitlements (
    user_id  INTEGER NOT NULL REFERENCES dashboard_users(id) ON DELETE CASCADE,
    project_co TEXT NOT NULL,
    PRIMARY KEY (user_id, project_co)
);
ALTER TABLE dim_llc ADD COLUMN IF NOT EXISTS portfolio TEXT;
ALTER TABLE entity_calendar_events ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ;
ALTER TABLE fact_dscr ADD COLUMN IF NOT EXISTS breach BOOLEAN;
ALTER TABLE fact_dscr ADD COLUMN IF NOT EXISTS covenant_min DOUBLE PRECISION;
ALTER TABLE fact_dscr ADD COLUMN IF NOT EXISTS period_month INTEGER;
ALTER TABLE fact_dscr ADD COLUMN IF NOT EXISTS period_year INTEGER;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS code_version TEXT;
ALTER TABLE fact_dscr DROP COLUMN IF EXISTS pass;
ALTER TABLE fact_dscr DROP COLUMN IF EXISTS period_end;
ALTER TABLE fact_dscr DROP COLUMN IF EXISTS period_start;"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    # Deliberately not reversible: undoing this would recreate the chain's
    # divergence from the schema file, which is the defect, not a state worth
    # restoring.
    pass
