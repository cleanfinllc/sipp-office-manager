"""Add dashboard_usage — what humans actually do in the dashboard (S9).

Revision ID: 0016_dashboard_usage
Revises: 0015_runs_correlation

The autonomous corpus tests what someone thought to write a scenario for.
This table records what people actually *use*, so the orchestrator can order
its corpus by real traffic and report the endpoints humans hit that no
scenario covers — the coverage gap that a hand-written corpus cannot see.

Deliberately NOT a copy of Cloud Logging's request log:

  - Cloud Logging needs ADC, has a retention window, and disappears from a
    local/DR deployment. This is first-party and survives both.
  - It records the FLOW (tab + endpoint + outcome + duration), which is the
    unit a scenario is written against. A raw httpRequest row is not.

Privacy is designed in, because these rows describe named people using a
production system in a repository sanitised for open-source release:

  - ``actor_hash`` is a salted SHA-256 of the IAP email, never the email. It
    is stable enough to count distinct users and to sequence one person's
    journey, and it cannot be reversed to a person without the salt.
  - No request bodies, no query strings, no response payloads. Path only,
    and the path is normalised (numeric ids collapsed to ``<id>``) so a run
    id or invoice id never lands here.

``ON CONFLICT`` is not used: this is an append-only event log, and the
aggregation into RAG documents happens on read.
"""
from alembic import op

revision = "0016_dashboard_usage"
down_revision = "0015_runs_correlation"
branch_labels = None
depends_on = None

_SQL = """
CREATE TABLE IF NOT EXISTS dashboard_usage (
    id           BIGSERIAL PRIMARY KEY,
    occurred_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor_hash   TEXT,           -- salted SHA-256 of the IAP email; never the email
    method       TEXT NOT NULL,
    path         TEXT NOT NULL,  -- normalised: numeric ids collapsed to <id>
    tab          TEXT,           -- dashboard tab inferred from the path, when known
    status       INTEGER NOT NULL,
    duration_ms  INTEGER,
    is_error     BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS dashboard_usage_time_idx  ON dashboard_usage (occurred_at DESC);
CREATE INDEX IF NOT EXISTS dashboard_usage_path_idx  ON dashboard_usage (path, status);
CREATE INDEX IF NOT EXISTS dashboard_usage_actor_idx ON dashboard_usage (actor_hash, occurred_at DESC);
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS dashboard_usage;")
