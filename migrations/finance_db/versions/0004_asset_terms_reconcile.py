"""Guard finance tables with the canonical Asset Terms columns (additive only).

Revision ID: 0004_asset_terms_reconcile
Revises: 0003_rename_project_co

The legacy finance tables (built by 0001_baseline) expose the older shape:
  sale_leasebacks.lease_payment_monthly / lease_term_years / id
  tax_equity_partnerships.flip_date / investor_share_pct
db/schema/schema_finance_db.sql and the Asset Terms AI ingestion write the
canonical shape described below. This reconciliation is ADDITIVE ONLY:
  - it never drops or renames the legacy columns (sync_finance_terms.py,
    the running app, and invoice/history consumers keep working),
  - every new column is ADD COLUMN IF NOT EXISTS (idempotent, safe on
    fresh schemas already built from schema_finance_db.sql).

The sync script and ingestion app read the canonical columns when present and
fall back to the legacy columns when a canonical one is missing.
"""
from alembic import op

revision = "0004_asset_terms_reconcile"
down_revision = "0003_rename_project_co"
branch_labels = None
depends_on = None


def _add(table: str, col: str, ddl: str) -> None:
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")


def _index(table: str, cols: str) -> None:
    op.execute(f"CREATE INDEX IF NOT EXISTS {table}_{cols.replace(', ', '_')}_idx ON {table} ({cols})")


def upgrade() -> None:
    # ── sale_leasebacks (canonical fields) ────────────────────────────────────
    _add("sale_leasebacks", "base_rent_monthly", "DOUBLE PRECISION")
    _add("sale_leasebacks", "term_years", "DOUBLE PRECISION")
    _add("sale_leasebacks", "rent_steps", "JSONB DEFAULT '[]'")
    _add("sale_leasebacks", "security_deposit", "DOUBLE PRECISION")
    _add("sale_leasebacks", "ebo_month", "INTEGER")
    _add("sale_leasebacks", "eol_residual_pct", "DOUBLE PRECISION")
    _add("sale_leasebacks", "itc_passed_to_lessor", "BOOLEAN DEFAULT TRUE")
    _add("sale_leasebacks", "rent_escalator_pct", "DOUBLE PRECISION DEFAULT 0")
    _add("sale_leasebacks", "start_date", "DATE")
    _add("sale_leasebacks", "term_months", "INTEGER")
    _add("sale_leasebacks", "lease_type", "TEXT DEFAULT 'operating'")
    _add("sale_leasebacks", "note_text", "TEXT")

    # ── tax_equity_partnerships (canonical fields) ────────────────────────────
    _add("tax_equity_partnerships", "target_flip_irr_pct", "DOUBLE PRECISION")
    _add("tax_equity_partnerships", "target_flip_date", "DATE")
    _add("tax_equity_partnerships", "asset_basis", "DOUBLE PRECISION DEFAULT 0")
    _add("tax_equity_partnerships", "agreement_date", "DATE")
    _add("tax_equity_partnerships", "post_flip_investor_pct", "DOUBLE PRECISION DEFAULT 5")
    _add("tax_equity_partnerships", "post_flip_sponsor_pct", "DOUBLE PRECISION DEFAULT 95")
    _add("tax_equity_partnerships", "sponsor_name", "TEXT")
    _add("tax_equity_partnerships", "itc_pct", "DOUBLE PRECISION DEFAULT 30")
    _add("tax_equity_partnerships", "investor_capital_commitment", "DOUBLE PRECISION DEFAULT 0")
    _add("tax_equity_partnerships", "sponsor_share_pct", "DOUBLE PRECISION DEFAULT 1")

    # ── debt_instruments (canonical fields) ───────────────────────────────────
    _add("debt_instruments", "index_ref", "TEXT")
    _add("debt_instruments", "spread_bps", "INTEGER DEFAULT 0")
    _add("debt_instruments", "day_count", "TEXT DEFAULT '30/360'")
    _add("debt_instruments", "payment_frequency", "TEXT DEFAULT 'monthly'")
    _add("debt_instruments", "rate_type", "TEXT DEFAULT 'fixed'")
    _add("debt_instruments", "maturity_date", "DATE")
    _add("debt_instruments", "facility_type", "TEXT DEFAULT 'term_loan'")
    _add("debt_instruments", "notes_text", "TEXT")

    # Indexes for the canonical join/upsert keys
    _index("sale_leasebacks", "project_co")
    _index("tax_equity_partnerships", "project_co")
    _index("debt_instruments", "project_co")


def downgrade() -> None:
    # Additive reconciliation is intentionally NOT reverted by default — dropping
    # these columns could break rows written with the canonical shape. Override
    # in a follow-up migration if a full rollback is ever required.
    pass