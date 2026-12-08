"""Drop a table nothing writes or reads any more.

A one-off report table was loaded by hand once (2026-06-20) and never again,
while the Performance tab kept preferring it over the daily feeds. The tab now
reads the daily KPI and capacity-factor tables only, the loader script is gone,
and the two revisions that created the table were removed from the chain
(0016 now follows 0013). This revision removes the table from databases that
already have it; a fresh database never creates it.

Revision ID: 0032_drop_unused_snapshot_table
Revises: 0031_agent_runs_attempts
"""
from alembic import op

revision = "0032_drop_unused_snapshot_table"
down_revision = "0031_agent_runs_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ae_pr_report;")


def downgrade() -> None:
    # Not restored: the table had no writer.
    pass
