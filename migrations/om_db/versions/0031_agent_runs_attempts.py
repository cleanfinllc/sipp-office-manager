"""agent_runs.attempts / first_started_at — retries are bounded by count and age.

Revision ID: 0031_agent_runs_attempts
Revises: 0030_agentic_case_loop

A run the model never answered, or one that crashed, is re-claimed under the
same trigger key. The re-claim resets ``started_at`` (stale-run detection needs
the CURRENT attempt's start), so a retry window measured on ``started_at``
restarted with every retry and never closed. ``first_started_at`` keeps the
first attempt's time and ``attempts`` caps the count.

Additive and idempotent; mirrored in db/schema_postgres.sql.
"""
from alembic import op

revision = "0031_agent_runs_attempts"
down_revision = "0030_agentic_case_loop"
branch_labels = None
depends_on = None

# first_started_at is added WITHOUT a default, backfilled, and only then given its
# default. ``ADD COLUMN ... DEFAULT NOW()`` stamps every existing row with the
# migration time, so the backfill that followed matched nothing and any existing
# failed run got a fresh 48-hour retry window.
_SQL = """
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS first_started_at TIMESTAMPTZ;
UPDATE agent_runs SET first_started_at = COALESCE(started_at, NOW())
 WHERE first_started_at IS NULL;
ALTER TABLE agent_runs ALTER COLUMN first_started_at SET DEFAULT NOW();
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute("ALTER TABLE agent_runs DROP COLUMN IF EXISTS first_started_at;")
    op.execute("ALTER TABLE agent_runs DROP COLUMN IF EXISTS attempts;")
