"""Wave 5: Environmental assets + depreciation in finance_db

Revision ID: 0002_environmental
Revises: 0001_baseline
"""
revision = "0002_environmental"
down_revision = "0001"

from alembic import op
import sqlalchemy as sa

def upgrade():
    op.create_table("environmental_assets",
        sa.Column("asset_id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("asset_type", sa.Text, nullable=False),
        sa.Column("vintage_year", sa.Integer, nullable=False),
        sa.Column("quantity", sa.Float),
        sa.Column("unit_price", sa.Float),
        sa.Column("status", sa.Text, server_default="pending"),
        sa.Column("registry", sa.Text),
        sa.Column("retirement_date", sa.Date),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_table("depreciation_schedule",
        sa.Column("dep_id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("asset_type", sa.Text, nullable=False),
        sa.Column("basis_amount", sa.Float, nullable=False),
        sa.Column("year", sa.Integer, nullable=False),
        sa.Column("dep_expense", sa.Float),
        sa.Column("accumulated", sa.Float),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("llc_name", "asset_type", "year"),
    )

def downgrade():
    op.drop_table("depreciation_schedule")
    op.drop_table("environmental_assets")
