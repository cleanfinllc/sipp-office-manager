"""Fix dashboard_user_prompts.user_id: live column is TEXT, schema says INTEGER.

Revision ID: 0013_prompts_user_id_int
Revises: 0012_reconcile_schema_file

Named short — `alembic_version.version_num` is `VARCHAR(32)`; the first
version of this migration used the full descriptive name
(`0013_dashboard_user_prompts_user_id_integer`, 43 chars) and the upgrade
ran the DDL successfully but failed writing its own version stamp with
`StringDataRightTruncation`, rolling the whole transaction back. Every other
revision in this chain is ≤32 chars for the same reason.

`0001_baseline.py` and `db/schema_postgres.sql` have always declared
`dashboard_user_prompts.user_id` as `INTEGER PRIMARY KEY REFERENCES
dashboard_users(id)`, but production's `office_manager_db` has it as bare
`TEXT` with no foreign key at all — confirmed live via
`scripts/cloud-sql-proxy.py query` against `information_schema.columns`.
`CREATE TABLE IF NOT EXISTS` is a no-op against a table that already exists
with the wrong column type, so no migration has ever corrected it; this is
the same class of drift `0012_reconcile_schema_file` fixed for other tables,
just never caught for this one.

The mismatch is why `/api/me/prompts` was crashing in production
(`dashboard/blueprints/ops.py::api_get_prompts`): `WHERE user_id = %s` binds
a Python int, Postgres parses the literal as `integer`, and comparing that
against a `text` column raises `UndefinedFunction: operator does not exist:
text = integer`. The one live row (`user_id='_noauth'`) is a leftover
sentinel from before `_prompts_user_id()` was changed to return `None` (and
skip the table entirely) for callers with no user record — current code
never writes that sentinel, so it can't be preserved across the type change.

Idempotent: only touches a database where the column is still `text`; a
no-op everywhere already fixed (including every fresh database, which gets
the correct type straight from `db/schema_postgres.sql`).
"""
from alembic import op

revision = "0013_prompts_user_id_int"
down_revision = "0012_reconcile_schema_file"
branch_labels = None
depends_on = None

_SQL = """
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'public' AND table_name = 'dashboard_user_prompts'
      AND column_name = 'user_id' AND data_type = 'text'
  ) THEN
    -- Rows that can't be cast to integer predate the current integer-FK
    -- contract (e.g. the retired "_noauth" sentinel) and have no valid
    -- dashboard_users match — drop them rather than fail the cast.
    DELETE FROM dashboard_user_prompts WHERE user_id !~ '^[0-9]+$';
    ALTER TABLE dashboard_user_prompts
      ALTER COLUMN user_id TYPE INTEGER USING user_id::integer;
    ALTER TABLE dashboard_user_prompts
      ADD CONSTRAINT dashboard_user_prompts_user_id_fkey
      FOREIGN KEY (user_id) REFERENCES dashboard_users(id) ON DELETE CASCADE;
  END IF;
END $$;
"""


def upgrade() -> None:
    op.execute(_SQL)


def downgrade() -> None:
    # Deliberately not reversible: reverting to TEXT would reintroduce the
    # defect this migration exists to fix, not restore a state worth having.
    pass
