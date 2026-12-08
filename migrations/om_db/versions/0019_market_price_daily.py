"""Replace the fabricated hourly market feed with real daily CAISO averages.

market_price_feed held 62 rows spanning 46 days in which lmp_dayahead was the
literal constant 35.0 — min == max — because the agent's config keys never
matched what the code read, so every run fell through to a hardcoded default.
Its `hour` column recorded the hour the agent happened to run, not a market
hour, and lmp_realtime was never populated at all. Nothing consumed the table
except the Text-to-SQL analyst, which described it as "ISO/RTO real-time and
day-ahead LMP" — a fabricated constant presented to an LLM as market truth.

The replacement stores one row per node per day, aggregated from real CAISO
OASIS day-ahead prices. Both averages are kept because a flat 24-hour mean is
the wrong benchmark for a solar PPA: prices peak after sundown and trough at
midday, so over the week of 2026-07-26 the flat mean ran 20–28% above the
solar-hours mean ($43.41 vs $34.76 on 07-26). Benchmarking a PPA rate against
the flat number would make a fair contract look underpriced.

market_price_feed is dropped rather than emptied: with the hourly layer
deliberately skipped it would have no writer, and an empty table under that
name still reads as a live feed. downgrade() recreates it (without the
fabricated rows, which were never worth preserving).

Revision ID: 0019_market_price_daily
Revises: 0018_site_uptime_daily
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision: str = "0019_market_price_daily"
down_revision = "0018_site_uptime_daily"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_price_daily",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("node", sa.Text(), nullable=False),
        sa.Column("price_date", sa.Date(), nullable=False),
        # DAM today; RTM/RTPD can be added later without a schema change.
        sa.Column("market_run", sa.Text(), nullable=False, server_default="DAM"),
        # Plain 24-hour arithmetic mean.
        sa.Column("avg_lmp_flat", sa.Float()),
        # Mean over HE8–18, the practical solar-capture proxy. A true
        # generation-weighted price needs hourly output, and cf_daily_summary
        # is daily-granularity, so this window is the best available.
        sa.Column("avg_lmp_solar", sa.Float()),
        sa.Column("min_lmp", sa.Float()),
        sa.Column("max_lmp", sa.Float()),
        # 24 normally; fewer on a DST or partial day, so a short day is visible
        # rather than silently averaged over a smaller denominator.
        sa.Column("hours_counted", sa.Integer()),
        sa.Column("source", sa.Text(), server_default="caiso_oasis"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.UniqueConstraint("node", "price_date", "market_run",
                            name="uq_market_price_daily_node_date_run"),
    )
    op.create_index("ix_market_price_daily_date", "market_price_daily", ["price_date"])

    op.drop_table("market_price_feed")


def downgrade() -> None:
    op.create_table(
        "market_price_feed",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("node", sa.Text(), nullable=False),
        sa.Column("price_date", sa.Date(), nullable=False),
        sa.Column("hour", sa.Integer(), nullable=False),
        sa.Column("lmp_realtime", sa.Float()),
        sa.Column("lmp_dayahead", sa.Float()),
        sa.Column("source", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()")),
        sa.UniqueConstraint("node", "price_date", "hour"),
    )
    op.drop_index("ix_market_price_daily_date", table_name="market_price_daily")
    op.drop_table("market_price_daily")
