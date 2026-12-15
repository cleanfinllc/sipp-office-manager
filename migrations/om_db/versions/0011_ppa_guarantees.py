"""Phase 9: PPA production guarantees.

Revision ID: 0011_ppa_guarantees
Revises: 0010_portfolios
"""
from alembic import op
import sqlalchemy as sa

revision = "0011_ppa_guarantees"
down_revision = "0010_portfolios"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ppa_production_guarantees",
        sa.Column("guarantee_id", sa.Integer(), primary_key=True),
        sa.Column("llc_name", sa.Text(), nullable=False),
        sa.Column("guarantee_type", sa.Text(), nullable=False,
                  server_default="annual_kwh"),
        sa.Column("guaranteed_value", sa.Float(), nullable=False),
        sa.Column("measurement", sa.Text(), nullable=False,
                  server_default="rolling_12mo"),
        sa.Column("shortfall_rate", sa.Float(), server_default="0"),
        sa.Column("basis", sa.Text()),
        sa.Column("start_date", sa.Date()),
        sa.Column("end_date", sa.Date()),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("ppa_production_guarantees")
