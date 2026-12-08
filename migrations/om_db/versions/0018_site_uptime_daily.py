"""Persist real site uptime; stop fabricating availability_pct.

`performance_kpi_daily.availability_pct` was computed as
`min(100, actual/expected*100)` — the performance ratio, clamped. That is a
production measure (how much energy came out vs. the baseline), not a
time-based availability measure (how long the plant was online). Two columns
held one number, and the clamp pinned the value to exactly 100.00 on every day
a site met its baseline. In July 2026 that reported Pine Hollow, PR 1 and
Crestline Harborview at 100% availability for months in which the AlsoEnergy
uptime report measured them at 84.9%, 91.8% and 85.7%.

Real availability already existed — the PPA invoicing pipeline parses the
AlsoEnergy uptime report every month — but it was written to an Excel workbook
and a JSON sidecar and never persisted, so nothing could query or reconcile it.

This migration adds the table that holds it, and nulls the fabricated column so
nothing keeps reading a computed production ratio as if it were uptime. No
information is lost: the old value is exactly `min(100, performance_ratio)`,
which is still on the row.

Revision ID: 0018_site_uptime_daily
Revises: 0017_curtailment_dedupe
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision: str = "0018_site_uptime_daily"
down_revision = "0017_curtailment_dedupe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keyed by the monitoring platform's site name, not site_id: the uptime
    # report covers 27 physical sites while site_registry holds one row per
    # project company. project_co is the join key, resolved via site-to-llc.json
    # and left NULL when a site is unmapped, so unmapped data is still captured.
    op.create_table(
        "site_uptime_daily",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("monitoring_site", sa.Text(), nullable=False),
        sa.Column("project_co", sa.Text()),
        sa.Column("report_date", sa.Date(), nullable=False),
        sa.Column("uptime_pct", sa.Float(), nullable=False),
        sa.Column("source", sa.Text(), server_default="ae_uptime_report"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        # Re-processing a month must update in place, never duplicate.
        sa.UniqueConstraint("monitoring_site", "report_date",
                            name="uq_site_uptime_site_date"),
    )
    op.create_index("ix_site_uptime_llc_date", "site_uptime_daily",
                    ["project_co", "report_date"])

    # Clear the fabricated values. Recomputable as min(100, performance_ratio).
    op.execute("UPDATE performance_kpi_daily SET availability_pct = NULL")


def downgrade() -> None:
    op.execute(
        "UPDATE performance_kpi_daily "
        "SET availability_pct = LEAST(100.0, performance_ratio) "
        "WHERE performance_ratio IS NOT NULL"
    )
    op.drop_index("ix_site_uptime_llc_date", table_name="site_uptime_daily")
    op.drop_table("site_uptime_daily")
