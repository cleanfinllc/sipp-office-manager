"""P2 D2+D3: Add curtailment_events and meter_trueup tables

Revision ID: 0009_curtailment_meter
Revises: 0008_bess_telemetry
"""
from alembic import op
import sqlalchemy as sa

revision = "0009_curtailment_meter"
down_revision = "0008_bess_telemetry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # D2: Curtailment Events
    op.create_table(
        "curtailment_events",
        sa.Column("event_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("llc_name", sa.Text(), nullable=False),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("site_registry.site_id"), nullable=True),
        sa.Column("start_ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cause", sa.Text(), nullable=True),
        sa.Column("lost_kwh", sa.Float(), server_default="0"),
        sa.Column("deemed_revenue_usd", sa.Float(), server_default="0"),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
    )
    op.create_index("ix_curtailment_site", "curtailment_events", ["site_id"])
    op.create_index("ix_curtailment_start", "curtailment_events", ["start_ts"])

    # D3: Meter True-Up
    op.create_table(
        "meter_trueup",
        sa.Column("trueup_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("llc_name", sa.Text(), nullable=False),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("site_registry.site_id"), nullable=True),
        sa.Column("period_year", sa.Integer(), nullable=False),
        sa.Column("period_month", sa.Integer(), nullable=False),
        sa.Column("logger_kwh", sa.Float(), server_default="0"),
        sa.Column("meter_kwh", sa.Float(), server_default="0"),
        sa.Column("variance_kwh", sa.Float(), server_default="0"),
        sa.Column("variance_pct", sa.Float(), server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.UniqueConstraint("site_id", "period_year", "period_month", name="uq_meter_trueup_site_period"),
    )
    op.create_index("ix_meter_trueup_llc", "meter_trueup", ["llc_name"])


def downgrade() -> None:
    op.drop_index("ix_meter_trueup_llc", table_name="meter_trueup")
    op.drop_table("meter_trueup")
    op.drop_index("ix_curtailment_start", table_name="curtailment_events")
    op.drop_index("ix_curtailment_site", table_name="curtailment_events")
    op.drop_table("curtailment_events")