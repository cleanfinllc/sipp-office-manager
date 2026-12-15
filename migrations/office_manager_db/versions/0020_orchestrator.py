"""orchestrator_turns / orchestrator_actions — the orchestrator's audit and
proposal tables.

Revision ID: 0020_orchestrator
Revises: 0019_rag_source_key_hybrid

One row per chat turn the orchestrator answered (what it looked at, what it
said) and one per action it proposed. An action executes only after a person
approves it; the executor claims the row atomically. Additive-and-idempotent,
mirrored in db/schema_postgres.sql.
"""
from alembic import op

revision = "0020_orchestrator"
down_revision = "0019_rag_source_key_hybrid"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS orchestrator_turns (
    turn_id         SERIAL PRIMARY KEY,
    session_id      TEXT NOT NULL,
    actor           TEXT,
    message         TEXT NOT NULL,
    intent          TEXT,
    recipe          TEXT,
    params          JSONB,
    answer          TEXT,
    sources         JSONB,
    tool_trace      JSONB,
    observed        JSONB,
    prompt_tokens   INTEGER,
    output_tokens   INTEGER,
    thought_tokens  INTEGER,
    status          TEXT NOT NULL DEFAULT 'ok',
    error           TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_orchestrator_turns_session "
               "ON orchestrator_turns (session_id, created_at DESC);")
    op.execute("""
CREATE TABLE IF NOT EXISTS orchestrator_actions (
    action_id       SERIAL PRIMARY KEY,
    turn_id         INTEGER REFERENCES orchestrator_turns(turn_id) ON DELETE SET NULL,
    session_id      TEXT,
    action          TEXT NOT NULL,
    args            JSONB NOT NULL DEFAULT '{}',
    args_hash       TEXT NOT NULL,
    label           TEXT,
    rationale       TEXT,
    mode            TEXT NOT NULL DEFAULT 'shadow',
    status          TEXT NOT NULL DEFAULT 'shadow',
    blocked_reason  TEXT,
    observed        JSONB,
    proposed_by     TEXT,
    decided_by      TEXT,
    decided_at      TIMESTAMPTZ,
    executed_at     TIMESTAMPTZ,
    result          JSONB,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_orchestrator_actions_pending "
               "ON orchestrator_actions (action, args_hash) "
               "WHERE status IN ('proposed', 'approving');")
    op.execute("CREATE INDEX IF NOT EXISTS ix_orchestrator_actions_turn "
               "ON orchestrator_actions (turn_id);")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS orchestrator_actions;")
    op.execute("DROP TABLE IF EXISTS orchestrator_turns;")
