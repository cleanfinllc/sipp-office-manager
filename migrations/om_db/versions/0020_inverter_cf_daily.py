"""Persist per-inverter daily CF history; stop overwriting the only copy.

`inverter_registry.last_cf_*` was overwritten on every daily run, so a
per-inverter reading destroyed the previous one the moment it landed. Nothing
could answer *when* an inverter flipped to zero, how long it had been low, or
whether today's number was an outlier or a trend — which is also why a healthy
inverter left no trace to compare against. See `docs/internal/CLINE_PROMPT.md` Task 1.

This migration adds the history table. It is keyed on the registry FK plus the
report date (names drift — the `... capacity (DC)` ticket-name suffix is the
proof), NULL `cf_pct` means UNKNOWN (a measured zero must never be represented
as 0.0), and `source` records provenance (`api` / `brief` / `backfill_bindata` /
`backfill_incident`) so reconstructed data can never be mistaken for measured
daily capture.

The `last_cf_*` columns on `inverter_registry` stay as a maintained cache of
the newest history row; the single writer refreshes them from this table.

Revision ID: 0020_inverter_cf_daily
Revises: 0019_market_price_daily
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision: str = "0020_inverter_cf_daily"
down_revision = "0019_market_price_daily"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inverter_cf_daily",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("inverter_id", sa.Integer(), sa.ForeignKey(
            "inverter_registry.inverter_id"), nullable=False),
        sa.Column("report_date", sa.Date(), nullable=False),
        sa.Column("cf_pct", sa.Float()),
        sa.Column("energy_kwh", sa.Float()),
        sa.Column("hours_reported", sa.Integer()),
        sa.Column("rated_kw", sa.Float()),
        sa.Column("status", sa.Text()),
        sa.Column("site_avg_cf_pct", sa.Float()),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("ae_site_name", sa.Text(), nullable=False),
        sa.Column("ae_inverter_name", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.text("NOW()")),
        # Re-processing a date must update in place, never duplicate.
        sa.UniqueConstraint("inverter_id", "report_date",
                            name="uq_inverter_cf_daily_inv_date"),
    )
    op.create_index("ix_inverter_cf_daily_date", "inverter_cf_daily",
                    ["report_date"])


def downgrade() -> None:
    op.drop_index("ix_inverter_cf_daily_date", table_name="inverter_cf_daily")
    op.drop_table("inverter_cf_daily")