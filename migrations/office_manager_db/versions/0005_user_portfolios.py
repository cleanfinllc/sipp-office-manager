"""Phase 7: Add user_portfolios table for dashboard portfolio filtering

Revision ID: 0005_user_portfolios
Revises: 0004_warehouse_facts
"""
from alembic import op
import sqlalchemy as sa

revision = "0005_user_portfolios"
down_revision = "0004_warehouse_facts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_portfolios",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("dashboard_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("portfolio_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "portfolio_id"),
    )


def downgrade() -> None:
    op.drop_table("user_portfolios")