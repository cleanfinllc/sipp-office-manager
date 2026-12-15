"""Add scope_key to rag_documents for cross-user RAG isolation (S1).

Revision ID: 0014_rag_documents_scope_key
Revises: 0013_prompts_user_id_int

Renumbered from 0013 to 0014 and re-chained: this and
0013_prompts_user_id_int both originally declared
`down_revision = "0012_reconcile_schema_file"` — a genuine two-head branch
(alembic upgrade head/database migrate-on-startup cannot resolve an
ambiguous "head" between them). They were developed in parallel on separate
branches and only collided once both merged to main. The column this
migration adds was independently applied to production's office_manager_db
weeks before either branch merged, which is what surfaced the collision:
reconciling that meant discovering it — see 0013_prompts_user_id_int's
docstring and PR #131 for the incident.

The RAG store previously scoped retrieval by doc_type ONLY, so a scoped
user's LLM answer text (which carries row-level LLC data) could be injected
into another user's SQL/routing prompt. Two independent defenses were added
in core/vector_store.py / core/data_analyst.py:

  1. The synthesized Answer is no longer persisted — only the reusable
     (question, SQL) pattern.
  2. A nullable scope_key column is recorded on upsert and enforced on
     search: scoped callers see `scope_key = :caller OR scope_key IS NULL`
     (NULL = deliberately global, e.g. curated routing examples).

This migration is additive-and-idempotent (`ADD COLUMN IF NOT EXISTS` /
`CREATE INDEX IF NOT EXISTS`) — a NO-OP on every database that already has
the column, matching the chain's forward-only reconcile doctrine.
"""
from alembic import op

revision = "0014_rag_documents_scope_key"
down_revision = "0013_prompts_user_id_int"
branch_labels = None
depends_on = None

_SQL = """
ALTER TABLE rag_documents ADD COLUMN IF NOT EXISTS scope_key TEXT;
CREATE INDEX IF NOT EXISTS rag_scope_idx ON rag_documents (doc_type, scope_key);
"""

def upgrade() -> None:
    op.execute(_SQL)

def downgrade() -> None:
    op.execute("ALTER TABLE rag_documents DROP COLUMN IF EXISTS scope_key;")
