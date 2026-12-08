"""LLM audit log (router + supervisor prompt/response) and AE Live query log.

Revision ID: 0009_llm_audit_ae_query_log
Revises: 0008_asset_terms_ingestion
"""
from alembic import op

revision = "0009_llm_audit_ae_query_log"
down_revision = "0008_asset_terms_ingestion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS llm_audit_log (
            id              SERIAL PRIMARY KEY,
            call_site       TEXT NOT NULL,
            run_id          INTEGER REFERENCES runs(id) ON DELETE SET NULL,
            routing_log_id  INTEGER REFERENCES routing_log(id) ON DELETE SET NULL,
            model           TEXT,
            prompt          TEXT,
            response        TEXT,
            latency_ms      INTEGER,
            error           TEXT,
            created_at      TEXT NOT NULL,
            CONSTRAINT chk_llm_audit_log_owner CHECK (run_id IS NOT NULL OR routing_log_id IS NOT NULL)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_llm_audit_log_run_id ON llm_audit_log (run_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_llm_audit_log_routing_log_id ON llm_audit_log (routing_log_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_llm_audit_log_call_site ON llm_audit_log (call_site)")

    op.execute("""
        CREATE TABLE IF NOT EXISTS ae_query_log (
            id            SERIAL PRIMARY KEY,
            question      TEXT NOT NULL,
            answer        TEXT,
            tool_trace    TEXT,
            allowed_llcs  TEXT,
            model         TEXT,
            source        TEXT,
            duration_ms   INTEGER,
            error         TEXT,
            created_at    TEXT NOT NULL
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_ae_query_log_created_at ON ae_query_log (created_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ae_query_log")
    op.execute("DROP TABLE IF EXISTS llm_audit_log")
