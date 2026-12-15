"""Wave 2 (om_db): ppa_rate_schedule, billing_adjustments.

Revision ID: 0004_billing_budget_contracts
Revises: 0003_storage

NOTE: budget, cost_allocation_rules and contracts were moved to the
office_manager_db (their spec owner) — they are provisioned by the
section-scoped db/schema_postgres.sql apply, not here. This revision now
only creates the two om_db-owned billing tables.
"""
revision = "0004_billing_budget_contracts"
down_revision = "0003_storage"

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

def upgrade():
    # D1: PPA Rate Schedule (om_db)
    op.create_table("ppa_rate_schedule",
        sa.Column("rate_id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("effective_date", sa.Date, nullable=False),
        sa.Column("structure", sa.Text, nullable=False, server_default="flat"),
        sa.Column("base_rate_per_kwh", sa.Float, nullable=False),
        sa.Column("escalator_pct", sa.Float, server_default="0"),
        sa.Column("escalator_anniversary", sa.Text),
        sa.Column("tou_periods", JSONB),
        sa.Column("tiers", JSONB),
        sa.Column("demand_charge_per_kw", sa.Float, server_default="0"),
        sa.Column("floor_rate", sa.Float),
        sa.Column("ceiling_rate", sa.Float),
        sa.Column("notes", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("llc_name", "effective_date"),
    )
    # D2/D3: Billing Adjustments (om_db)
    op.create_table("billing_adjustments",
        sa.Column("adj_id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("period", sa.Text, nullable=False),
        sa.Column("adj_type", sa.Text, nullable=False),
        sa.Column("kwh_delta", sa.Float, server_default="0"),
        sa.Column("amount_usd", sa.Float, server_default="0"),
        sa.Column("basis", sa.Text),
        sa.Column("source_ref", sa.Text),
        sa.Column("approved", sa.Boolean, server_default=sa.text("FALSE")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_billing_adj_llc", "billing_adjustments", ["llc_name"])

def downgrade():
    for t in ["billing_adjustments", "ppa_rate_schedule"]:
        op.drop_table(t)
