"""finance_db baseline — all v2 finance tables.

Revision: 0001
Revises: None
Create Date: 2026-06-08
"""
from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "debt_instruments",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("lender", sa.Text, nullable=False),
        sa.Column("facility_type", sa.Text, server_default="term_loan"),
        sa.Column("principal", sa.Float, nullable=False),
        sa.Column("rate_pct", sa.Float, nullable=False),
        sa.Column("rate_type", sa.Text, server_default="fixed"),
        sa.Column("index_ref", sa.Text),
        sa.Column("spread_bps", sa.Integer, server_default="0"),
        sa.Column("maturity_date", sa.Date),
        sa.Column("payment_frequency", sa.Text, server_default="monthly"),
        sa.Column("day_count", sa.Text, server_default="30/360"),
        sa.Column("status", sa.Text, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_debt_llc", "debt_instruments", ["llc_name"])

    op.create_table(
        "debt_schedule",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("instrument_id", sa.Integer, sa.ForeignKey("debt_instruments.id"), nullable=False),
        sa.Column("payment_date", sa.Date, nullable=False),
        sa.Column("beginning_balance", sa.Float),
        sa.Column("principal_payment", sa.Float),
        sa.Column("interest_payment", sa.Float),
        sa.Column("ending_balance", sa.Float),
        sa.Column("actual_payment", sa.Float),
        sa.Column("paid_date", sa.Date),
        sa.UniqueConstraint("instrument_id", "payment_date"),
    )

    op.create_table(
        "tax_equity_partnerships",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("investor_name", sa.Text, nullable=False),
        sa.Column("structure_type", sa.Text, server_default="partnership_flip"),
        sa.Column("flip_date", sa.Date),
        sa.Column("investor_share_pct", sa.Float, server_default="0.99"),
        sa.Column("sponsor_share_pct", sa.Float, server_default="0.01"),
        sa.Column("itc_pct", sa.Float, server_default="0.30"),
        sa.Column("status", sa.Text, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_te_llc", "tax_equity_partnerships", ["llc_name"])

    op.create_table(
        "te_allocations",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("partnership_id", sa.Integer, sa.ForeignKey("tax_equity_partnerships.id"), nullable=False),
        sa.Column("tax_year", sa.Integer, nullable=False),
        sa.Column("investor_alloc_pct", sa.Float),
        sa.Column("sponsor_alloc_pct", sa.Float),
        sa.Column("investor_alloc_amount", sa.Float),
        sa.Column("sponsor_alloc_amount", sa.Float),
        sa.UniqueConstraint("partnership_id", "tax_year"),
    )

    op.create_table(
        "te_capital_accounts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("partnership_id", sa.Integer, sa.ForeignKey("tax_equity_partnerships.id"), nullable=False),
        sa.Column("as_of_date", sa.Date, nullable=False),
        sa.Column("investor_balance", sa.Float),
        sa.Column("sponsor_balance", sa.Float),
        sa.Column("contributions_ytd", sa.Float, server_default="0"),
        sa.Column("distributions_ytd", sa.Float, server_default="0"),
        sa.UniqueConstraint("partnership_id", "as_of_date"),
    )

    op.create_table(
        "sale_leasebacks",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("lessor", sa.Text, nullable=False),
        sa.Column("sale_price", sa.Float),
        sa.Column("lease_payment_monthly", sa.Float),
        sa.Column("lease_term_years", sa.Float),
        sa.Column("ebo_date", sa.Date),
        sa.Column("ebo_price", sa.Float),
        sa.Column("status", sa.Text, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_slb_llc", "sale_leasebacks", ["llc_name"])

    op.create_table(
        "slb_schedule",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("slb_id", sa.Integer, sa.ForeignKey("sale_leasebacks.id"), nullable=False),
        sa.Column("payment_date", sa.Date, nullable=False),
        sa.Column("payment_amount", sa.Float),
        sa.Column("principal_portion", sa.Float),
        sa.Column("interest_portion", sa.Float),
        sa.Column("remaining_balance", sa.Float),
        sa.UniqueConstraint("slb_id", "payment_date"),
    )

    op.create_table(
        "covenants",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("instrument_id", sa.Integer, sa.ForeignKey("debt_instruments.id"), nullable=False),
        sa.Column("covenant_type", sa.Text, nullable=False),
        sa.Column("threshold", sa.Float, nullable=False),
        sa.Column("measurement_freq", sa.Text, server_default="quarterly"),
        sa.Column("description", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )

    op.create_table(
        "dscr_results",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("period_end", sa.Date, nullable=False),
        sa.Column("cfads", sa.Float),
        sa.Column("debt_service", sa.Float),
        sa.Column("dscr", sa.Float),
        sa.Column("covenant_id", sa.Integer, sa.ForeignKey("covenants.id")),
        sa.Column("pass", sa.Boolean),
        sa.Column("calculated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("llc_name", "period_start", "period_end"),
    )

    op.create_table(
        "reserve_accounts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("instrument_id", sa.Integer, sa.ForeignKey("debt_instruments.id")),
        sa.Column("reserve_type", sa.Text, nullable=False),
        sa.Column("target_balance", sa.Float),
        sa.Column("current_balance", sa.Float),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_reserve_llc", "reserve_accounts", ["llc_name"])

    op.create_table(
        "reserve_balances",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("reserve_id", sa.Integer, sa.ForeignKey("reserve_accounts.id"), nullable=False),
        sa.Column("as_of_date", sa.Date, nullable=False),
        sa.Column("balance", sa.Float),
        sa.Column("contribution", sa.Float, server_default="0"),
        sa.Column("withdrawal", sa.Float, server_default="0"),
        sa.Column("interest_earned", sa.Float, server_default="0"),
        sa.UniqueConstraint("reserve_id", "as_of_date"),
    )

    op.create_table(
        "rec_ledger",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("vintage_month", sa.Text),
        sa.Column("mwh_generated", sa.Float),
        sa.Column("rec_type", sa.Text, server_default="rec"),
        sa.Column("certificates", sa.Float, server_default="0"),
        sa.Column("status", sa.Text, server_default="pending"),
        sa.Column("price_per_cert", sa.Float),
        sa.Column("proceeds_usd", sa.Float, server_default="0"),
        sa.Column("registry_ref", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("llc_name", "vintage_month", "rec_type"),
    )

    # depreciation_schedule is created with the spec shape in 0002_environmental


def downgrade() -> None:
    op.drop_table("rec_ledger")
    op.drop_table("reserve_balances")
    op.drop_table("reserve_accounts")
    op.drop_table("dscr_results")
    op.drop_table("covenants")
    op.drop_table("slb_schedule")
    op.drop_table("sale_leasebacks")
    op.drop_table("te_capital_accounts")
    op.drop_table("te_allocations")
    op.drop_table("tax_equity_partnerships")
    op.drop_table("debt_schedule")
    op.drop_table("debt_instruments")