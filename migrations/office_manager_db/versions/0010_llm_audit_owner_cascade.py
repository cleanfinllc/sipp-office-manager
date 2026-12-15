"""llm_audit_log owner FKs must CASCADE, not SET NULL.

Revision ID: 0010_llm_audit_owner_cascade
Revises: 0009_llm_audit_ae_query_log

0009 created the table with two mutually incompatible rules:

    run_id         INTEGER REFERENCES runs(id)        ON DELETE SET NULL,
    routing_log_id INTEGER REFERENCES routing_log(id) ON DELETE SET NULL,
    CONSTRAINT chk_llm_audit_log_owner
        CHECK (run_id IS NOT NULL OR routing_log_id IS NOT NULL)

Deleting a run sets `run_id = NULL` on its audit rows; `routing_log_id` is
already NULL for supervisor calls, so the CHECK rejects the update and the
DELETE fails:

    psycopg2.errors.CheckViolation: new row for relation "llm_audit_log"
    violates check constraint "chk_llm_audit_log_owner"

Every run the supervisor reviewed has such a row, so `DELETE /api/runs/delete/<id>`
returned 500 for essentially every real run. It went unnoticed because the audit
table did not exist on the live database at all — 0009 was never applied there —
so the failure could only appear once the table was deployed.

CASCADE is the coherent reading of the CHECK: an audit row must name an owner,
and an audit row whose owner has been deleted cannot be traced back to a
decision, so it is deleted with it.
"""
from alembic import op

revision = "0010_llm_audit_owner_cascade"
down_revision = "0009_llm_audit_ae_query_log"
branch_labels = None
depends_on = None


def _recreate_fk(column: str, ref_table: str, on_delete: str) -> None:
    """Drop whatever FK constrains `column` and recreate it with `on_delete`.

    The 0009 constraint was created inline and carries a generated name, so it
    is looked up rather than assumed.
    """
    op.execute(
        f"DO $$ DECLARE cname TEXT; BEGIN "
        f"  SELECT con.conname INTO cname "
        f"    FROM pg_constraint con "
        f"    JOIN pg_class rel ON rel.oid = con.conrelid "
        f"    JOIN pg_attribute att ON att.attrelid = con.conrelid "
        f"                         AND att.attnum = ANY(con.conkey) "
        f"   WHERE rel.relname = 'llm_audit_log' AND con.contype = 'f' "
        f"     AND att.attname = '{column}' LIMIT 1; "
        f"  IF cname IS NOT NULL THEN "
        f"    EXECUTE format('ALTER TABLE llm_audit_log DROP CONSTRAINT %I', cname); "
        f"  END IF; "
        f"  ALTER TABLE llm_audit_log "
        f"    ADD CONSTRAINT llm_audit_log_{column}_fkey "
        f"    FOREIGN KEY ({column}) REFERENCES {ref_table}(id) ON DELETE {on_delete}; "
        f"END $$;"
    )


def upgrade() -> None:
    op.execute(
        "DO $$ BEGIN "
        "  IF EXISTS (SELECT 1 FROM information_schema.tables "
        "             WHERE table_name = 'llm_audit_log') THEN "
        # Orphans cannot exist under the CHECK, but a database that predates it
        # (or had it dropped) could hold them; they would block the new FK.
        "    DELETE FROM llm_audit_log WHERE run_id IS NULL AND routing_log_id IS NULL; "
        "  END IF; "
        "END $$;"
    )
    _recreate_fk("run_id", "runs", "CASCADE")
    _recreate_fk("routing_log_id", "routing_log", "CASCADE")


def downgrade() -> None:
    _recreate_fk("run_id", "runs", "SET NULL")
    _recreate_fk("routing_log_id", "routing_log", "SET NULL")
