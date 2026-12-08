"""Phase 8: per-portfolio user roles — replaces the unused user_portfolios table.

A user's authorization becomes portfolio-scoped: (user_id, portfolio_config_id,
role_name). The global 'admin' role in dashboard_user_roles remains the
platform-admin tier (sees all portfolios, manages users).

Revision ID: 0006_user_portfolio_roles
Revises: 0005_user_portfolios
"""
from alembic import op
import sqlalchemy as sa

revision = "0006_user_portfolio_roles"
down_revision = "0005_user_portfolios"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("user_portfolios")
    op.create_table(
        "user_portfolio_roles",
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("dashboard_users.id", ondelete="CASCADE"),
                  nullable=False),
        # config id ('port_1'); portfolios live in om_db so no cross-DB FK
        sa.Column("portfolio_config_id", sa.Text(), nullable=False),
        sa.Column("role_name", sa.Text(), nullable=False),
        sa.Column("granted_by", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("user_id", "portfolio_config_id", "role_name"),
    )


def downgrade() -> None:
    op.drop_table("user_portfolio_roles")
    op.create_table(
        "user_portfolios",
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("dashboard_users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("portfolio_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "portfolio_id"),
    )
