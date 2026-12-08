"""P1-3: Add telemetry columns to bess_daily_summary (soh_pct, soc_avg/min/max_pct, throughput_mwh, availability_pct, max_temp_c)

Revision ID: 0008_bess_telemetry
Revises: 0007_storage_warranty_soh
"""
from alembic import op
import sqlalchemy as sa

revision = "0008_bess_telemetry"
down_revision = "0007_storage_warranty_soh"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bess_daily_summary", sa.Column("soh_pct", sa.DOUBLE_PRECISION(), nullable=True))
    op.add_column("bess_daily_summary", sa.Column("soc_avg_pct", sa.DOUBLE_PRECISION(), nullable=True))
    op.add_column("bess_daily_summary", sa.Column("soc_min_pct", sa.DOUBLE_PRECISION(), nullable=True))
    op.add_column("bess_daily_summary", sa.Column("soc_max_pct", sa.DOUBLE_PRECISION(), nullable=True))
    op.add_column("bess_daily_summary", sa.Column("throughput_mwh", sa.DOUBLE_PRECISION(), nullable=True, server_default="0"))
    op.add_column("bess_daily_summary", sa.Column("availability_pct", sa.DOUBLE_PRECISION(), nullable=True))
    op.add_column("bess_daily_summary", sa.Column("max_temp_c", sa.DOUBLE_PRECISION(), nullable=True))


def downgrade() -> None:
    op.drop_column("bess_daily_summary", "max_temp_c")
    op.drop_column("bess_daily_summary", "availability_pct")
    op.drop_column("bess_daily_summary", "throughput_mwh")
    op.drop_column("bess_daily_summary", "soc_max_pct")
    op.drop_column("bess_daily_summary", "soc_min_pct")
    op.drop_column("bess_daily_summary", "soc_avg_pct")
    op.drop_column("bess_daily_summary", "soh_pct")