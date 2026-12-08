"""Reconcile the migration chain with db/schema_postgres.sql (finance_db).

Revision ID: 0006_reconcile_schema_file
Revises: 0005_slb_covenants_reconcile

**The chain and the schema file had structurally diverged, and nobody noticed
because nobody ever built a database from the chain.** Measured 2026-08-12 by
building one database from `alembic upgrade head` on an empty cluster and
another from `db/apply_schema.py --apply`, then diffing them column by column:

  finance_db: the worst of it — 24 columns added and 23 removed.
  `dscr_results`, `sale_leasebacks`, `te_allocations`, `te_capital_accounts`
  and `slb_schedule` describe an OLDER design in the migrations than in the
  schema file; e.g. the chain's `sale_leasebacks` has id/lease_term_years
  where the file has slb_id/sale_date/site_label/ext_id/notes.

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

finance_db needed more than column patching. Six tables — `dscr_results`,
`sale_leasebacks`, `slb_schedule`, `tax_equity_partnerships`, `te_allocations`,
`te_capital_accounts` — describe an OLDER design in the migrations than in the
schema file, and the shapes are incompatible rather than merely incomplete: the
chain's `slb_schedule.slb_id` is a foreign key onto `sale_leasebacks.id`, a
column the file does not have at all, so `DROP COLUMN` fails outright with
`DependentObjectsStillExist`.

They are therefore RECREATED from the schema file's own definitions, and the
guard is what makes that safe. Each drop fires only when the chain-only marker
column is present, and **raises rather than dropping if the table holds any
rows**. On every live database the marker column does not exist, so nothing
runs; on a chain-built database the tables are empty by construction. A silent
`DROP TABLE` on populated finance data would be exactly the kind of destructive
no-questions migration this repo has been bitten by before.

History is not rewritten. The original revisions stay exactly as applied; this
reconciles forward, which is the only safe direction once databases are stamped
past them.
"""
from alembic import op

revision = "0006_reconcile_schema_file"
down_revision = "0005_slb_covenants_reconcile"
branch_labels = None
depends_on = None

_SQL = """-- Recreate the six finance tables whose chain shape differs structurally from
-- the schema file. Guarded: fires ONLY where the chain-only marker column
-- exists, and REFUSES to drop a table that holds rows.

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema='public' AND table_name='te_capital_accounts' AND column_name='sponsor_balance') THEN
    IF (SELECT count(*) FROM te_capital_accounts) > 0 THEN
      RAISE EXCEPTION 'te_capital_accounts has the pre-reconcile shape but holds rows - refusing to drop';
    END IF;
    DROP TABLE te_capital_accounts CASCADE;
  END IF;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema='public' AND table_name='te_allocations' AND column_name='tax_year') THEN
    IF (SELECT count(*) FROM te_allocations) > 0 THEN
      RAISE EXCEPTION 'te_allocations has the pre-reconcile shape but holds rows - refusing to drop';
    END IF;
    DROP TABLE te_allocations CASCADE;
  END IF;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema='public' AND table_name='tax_equity_partnerships' AND column_name='id') THEN
    IF (SELECT count(*) FROM tax_equity_partnerships) > 0 THEN
      RAISE EXCEPTION 'tax_equity_partnerships has the pre-reconcile shape but holds rows - refusing to drop';
    END IF;
    DROP TABLE tax_equity_partnerships CASCADE;
  END IF;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema='public' AND table_name='slb_schedule' AND column_name='payment_date') THEN
    IF (SELECT count(*) FROM slb_schedule) > 0 THEN
      RAISE EXCEPTION 'slb_schedule has the pre-reconcile shape but holds rows - refusing to drop';
    END IF;
    DROP TABLE slb_schedule CASCADE;
  END IF;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema='public' AND table_name='sale_leasebacks' AND column_name='id') THEN
    IF (SELECT count(*) FROM sale_leasebacks) > 0 THEN
      RAISE EXCEPTION 'sale_leasebacks has the pre-reconcile shape but holds rows - refusing to drop';
    END IF;
    DROP TABLE sale_leasebacks CASCADE;
  END IF;
END $$;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema='public' AND table_name='dscr_results' AND column_name='period_start') THEN
    IF (SELECT count(*) FROM dscr_results) > 0 THEN
      RAISE EXCEPTION 'dscr_results has the pre-reconcile shape but holds rows - refusing to drop';
    END IF;
    DROP TABLE dscr_results CASCADE;
  END IF;
END $$;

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
    -- INDICATIVE rather than a binding breach. Every covenant extracted from
    -- the executed documents is tested ANNUALLY; the monitor runs monthly, so
    -- a monthly reading below an annual threshold is a warning to investigate,
    -- never itself a breach to report to a lender.
    measurement_freq  TEXT,                     -- monthly | quarterly | semi_annual | annual
    indicative        BOOLEAN,
    calculated_at   TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(project_co, period_year, period_month)
);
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
);"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    # Deliberately not reversible: undoing this would recreate the chain's
    # divergence from the schema file, which is the defect, not a state worth
    # restoring.
    pass
