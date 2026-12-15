"""agent_runs, agent_proposals, mail_cursor — the case agent's durable state.

Revision ID: 0030_agentic_case_loop
Revises: 0029_pm_template_work_category

A case run is one short pass; Postgres is the durable state (no LangGraph
checkpointer). Three tables and two columns:

* ``agent_runs`` — one row per (incident, trigger, trigger_key). The UNIQUE
  constraint IS the idempotency guarantee: a repeated trigger key is skipped
  rather than re-run, which is what makes the mail poll safe to retry and the
  ``reset=True`` fallback scan cheap.
* ``agent_proposals`` — the decision record AND the label stream. Every human
  approve/reject/edit is a supervised example; ``edited_args`` is kept separate
  from ``args`` so the difference is recoverable.
* ``mail_cursor`` — one row per (purpose, provider, mailbox). Advanced only
  AFTER the batch's case events are committed.
* ``incident_tracker.follow_up_at`` / ``follow_up_reason`` — the timer trigger's
  input. A follow-up date on a ticket is how the agent wakes itself.

The one-live-proposal index is PARTIAL on purpose (``WHERE status IN
('pending','shadow')``). It is not used as an ``ON CONFLICT`` arbiter: the
executor checks-then-inserts inside the run's transaction, because a partial
arbiter has to repeat its predicate and that is easy to get wrong. The index
still enforces "one live proposal per (incident, action, args)".

Additive and idempotent; mirrored in ``db/schema/schema_om_db.sql`` and
``db/schema_postgres.sql``.
"""
from alembic import op

revision = "0030_agentic_case_loop"
down_revision = "0029_pm_template_work_category"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_runs (
            run_id          SERIAL PRIMARY KEY,
            incident_id     INTEGER NOT NULL REFERENCES incident_tracker(incident_id),
            trigger         TEXT NOT NULL,
            trigger_key     TEXT NOT NULL,
            case_hash       TEXT,
            model           TEXT,
            prompt_hash     TEXT,
            prompt_tokens   INTEGER,
            output_tokens   INTEGER,
            thought_tokens  INTEGER,
            status          TEXT NOT NULL DEFAULT 'ok',
            error           TEXT,
            started_at      TIMESTAMPTZ DEFAULT NOW(),
            finished_at     TIMESTAMPTZ,
            UNIQUE (incident_id, trigger, trigger_key)
        );
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_agent_runs_incident
            ON agent_runs (incident_id, started_at DESC);
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_proposals (
            proposal_id     SERIAL PRIMARY KEY,
            run_id          INTEGER REFERENCES agent_runs(run_id) ON DELETE SET NULL,
            incident_id     INTEGER NOT NULL REFERENCES incident_tracker(incident_id),
            action          TEXT NOT NULL,
            args            JSONB NOT NULL DEFAULT '{}',
            args_hash       TEXT NOT NULL,
            rationale       TEXT,
            evidence_refs   JSONB,
            confidence      REAL,
            mode            TEXT NOT NULL DEFAULT 'shadow',
            status          TEXT NOT NULL DEFAULT 'shadow',
            blocked_reason  TEXT,
            decided_by      TEXT,
            decided_at      TIMESTAMPTZ,
            edited_args     JSONB,
            executed_at     TIMESTAMPTZ,
            result          JSONB,
            created_at      TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS agent_proposals_live_uidx
            ON agent_proposals (incident_id, action, args_hash)
            WHERE status IN ('pending', 'shadow');
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_agent_proposals_incident
            ON agent_proposals (incident_id, created_at DESC);
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS mail_cursor (
            purpose     TEXT NOT NULL,
            provider    TEXT NOT NULL,
            mailbox     TEXT NOT NULL DEFAULT '',
            cursor      TEXT NOT NULL,
            updated_at  TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (purpose, provider, mailbox)
        );
    """)

    op.execute("ALTER TABLE incident_tracker "
               "ADD COLUMN IF NOT EXISTS follow_up_at DATE;")
    op.execute("ALTER TABLE incident_tracker "
               "ADD COLUMN IF NOT EXISTS follow_up_reason TEXT;")


def downgrade() -> None:
    op.execute("ALTER TABLE incident_tracker DROP COLUMN IF EXISTS follow_up_reason;")
    op.execute("ALTER TABLE incident_tracker DROP COLUMN IF EXISTS follow_up_at;")
    op.execute("DROP TABLE IF EXISTS mail_cursor;")
    op.execute("DROP TABLE IF EXISTS agent_proposals;")
    op.execute("DROP TABLE IF EXISTS agent_runs;")
