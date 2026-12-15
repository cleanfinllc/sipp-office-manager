"""Phase 7: Add portfolios table + site_registry.portfolio_id FK

Revision ID: 0010_portfolios
Revises: 0009_curtailment_meter
"""
from alembic import op
import sqlalchemy as sa

revision = "0010_portfolios"
down_revision = "0009_curtailment_meter"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "portfolios",
        sa.Column("portfolio_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("config_id", sa.Text(), nullable=False, unique=True),
        sa.Column("legal_name", sa.Text(), nullable=False, unique=True),
        sa.Column("short_name", sa.Text()),
        sa.Column("type", sa.Text(), server_default="holding_company", nullable=False),
        sa.Column("asset_class", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.add_column(
        "site_registry",
        sa.Column("portfolio_id", sa.Integer(), sa.ForeignKey("portfolios.portfolio_id"), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("site_registry", "portfolio_id")
    op.drop_table("portfolios")