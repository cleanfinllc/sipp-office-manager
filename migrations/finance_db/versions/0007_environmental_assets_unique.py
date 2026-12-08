"""environmental_assets: one row per (project_co, asset_type, vintage_year).

Revision ID: 0007_environmental_assets_unique
Revises: 0006_reconcile_schema_file

``run_rec_tracker.py`` inserts with ``ON CONFLICT DO NOTHING`` into a table that
had no unique constraint, so the clause could never fire and every monthly run
appended another identical row. Existing duplicates are collapsed to the oldest
row (lowest asset_id) before the index is built; production held 0 rows when
this was written.

Additive-and-idempotent, mirrored in db/schema_postgres.sql.
"""
from alembic import op

revision = "0007_environmental_assets_unique"
down_revision = "0006_reconcile_schema_file"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM environmental_assets a
        USING environmental_assets b
        WHERE a.project_co = b.project_co
          AND a.asset_type = b.asset_type
          AND a.vintage_year = b.vintage_year
          AND a.asset_id > b.asset_id
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_environmental_assets_vintage "
        "ON environmental_assets(project_co, asset_type, vintage_year)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_environmental_assets_vintage")
