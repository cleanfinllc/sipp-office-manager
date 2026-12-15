"""Add correlation metadata columns to the runs table (Gap 3).

Revision ID: 0015_runs_correlation
Revises: 0014_rag_documents_scope_key

Adds:
  - entry_trace TEXT — the Cloud Logging trace ID that correlates this run's
    telemetry, so the orchestrator can jump from a failing run to its app logs
    without a separate correlation step.
  - correlation_quality TEXT — 'exact', 'fallback', or 'none', recording whether
    the trace join was precise or a time-window heuristic.
  - thread_id TEXT — logical thread/component name within the orchestrator
    session, so parallel component checks can be tracked independently.

These columns are additive-and-idempotent (ALTER TABLE ADD COLUMN IF NOT EXISTS)
and are a NO-OP on every database that already has them.
"""

from alembic import op

revision = "0015_runs_correlation"
down_revision = "0014_rag_documents_scope_key"
branch_labels = None
depends_on = None

_SQL = """
ALTER TABLE runs ADD COLUMN IF NOT EXISTS entry_trace TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS correlation_quality TEXT DEFAULT 'none';
ALTER TABLE runs ADD COLUMN IF NOT EXISTS thread_id TEXT;
CREATE INDEX IF NOT EXISTS idx_runs_entry_trace ON runs (entry_trace);
CREATE INDEX IF NOT EXISTS idx_runs_thread_id ON runs (thread_id);
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE runs DROP COLUMN IF EXISTS entry_trace;
        ALTER TABLE runs DROP COLUMN IF EXISTS correlation_quality;
        ALTER TABLE runs DROP COLUMN IF EXISTS thread_id;
    """)