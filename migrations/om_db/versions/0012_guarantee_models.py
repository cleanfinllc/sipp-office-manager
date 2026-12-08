"""Phase 10b: pluggable PPA guarantee models + weather-adjusted baseline.

Revision ID: 0012_guarantee_models
Revises: 0011_ppa_guarantees
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0012_guarantee_models"
down_revision = "0011_ppa_guarantees"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # named guarantee structure per PPA ('meor_weather_adjusted', 'fixed_annual_kwh', ...)
    op.add_column("ppa_production_guarantees",
                  sa.Column("guarantee_model", sa.Text(), nullable=False,
                            server_default="fixed_annual_kwh"))
    op.add_column("ppa_production_guarantees",
                  sa.Column("model_params", JSONB(), nullable=True))

    # model-agnostic per-contract-year value table (e.g. executed MEOR tables)
    op.create_table(
        "guarantee_schedule",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("guarantee_id", sa.Integer(),
                  sa.ForeignKey("ppa_production_guarantees.guarantee_id",
                                ondelete="CASCADE"), nullable=False),
        sa.Column("contract_year", sa.Integer(), nullable=False),
        sa.Column("guaranteed_kwh", sa.Float(), nullable=False),
        sa.UniqueConstraint("guarantee_id", "contract_year"),
    )

    # weather-adjusted expected energy per LLC per actual month (PowerTrack)
    op.create_table(
        "weather_adjusted_baseline",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("llc_name", sa.Text(), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("month", sa.Integer(), nullable=False),
        sa.Column("wa_expected_kwh", sa.Float(), nullable=False),
        sa.Column("source", sa.Text(), server_default="powertrack"),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now()),
        sa.UniqueConstraint("llc_name", "year", "month"),
    )


def downgrade() -> None:
    op.drop_table("weather_adjusted_baseline")
    op.drop_table("guarantee_schedule")
    op.drop_column("ppa_production_guarantees", "model_params")
    op.drop_column("ppa_production_guarantees", "guarantee_model")
