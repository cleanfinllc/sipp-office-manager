"""routing_log: fold the legacy `ollama_model` into `llm_model`, then drop it.

Revision ID: 0011_routing_log_drop_ollama
Revises: 0010_llm_audit_owner_cascade

`db/schema_postgres.sql` declares `routing_log.llm_model`. The live local
database has BOTH that column and a legacy `ollama_model` left from when Ollama
was the routing backend, and the split is a clean historical cutover — measured
2026-08-12 across 200 rows:

    both set        :   0
    only ollama     : 157
    only llm_model  :  43
    neither         :   0

So the two columns are one logical field recorded under two names at different
times, and **dropping `ollama_model` without backfilling would lose the model
attribution for 157 runs**.

`core/run_history.py` already reads whichever column exists (it probes
`llm_model` then `ollama_model`), which is why nothing failed and why the
duplicate survived unnoticed. That compatibility shim is the reason to fix the
data rather than leave it: a fresh build from the schema file — which is what a
new Cloud SQL deployment gets — has only `llm_model`, so the legacy values would
simply be absent there and local and cloud would disagree about history.

Backfill is `WHERE llm_model IS NULL` so it can never overwrite a canonical
value, and the whole migration is safe to re-run.

Irreversible by design: `downgrade` re-adds the column but cannot know which of
the restored values were originally recorded under the legacy name.
"""
from alembic import op

revision = "0011_routing_log_drop_ollama"
down_revision = "0010_llm_audit_owner_cascade"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nothing to do where the legacy column was never created (a fresh build
    # from schema_postgres.sql, e.g. a new Cloud SQL database).
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'routing_log' AND column_name = 'ollama_model'
            ) THEN
                UPDATE routing_log
                   SET llm_model = ollama_model
                 WHERE llm_model IS NULL
                   AND ollama_model IS NOT NULL;

                ALTER TABLE routing_log DROP COLUMN ollama_model;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE routing_log ADD COLUMN IF NOT EXISTS ollama_model TEXT")
