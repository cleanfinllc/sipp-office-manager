"""pm_templates.work_category — the trade a PM ticket routes to.

Revision ID: 0029_pm_template_work_category
Revises: 0028_dispatch_log_draft_status

The PM scheduler sent every template not named "Panel Washing" to the pest
vendor. The category is now a column a human can set per template. Existing
templates are backfilled with exactly today's routing so nothing changes until
someone edits one.

NOTE for the integrator: 0026/0027 are reserved for other workstreams;
re-point ``down_revision`` at the then-current om_db head at merge time.
Additive and idempotent; mirrored in db/schema_postgres.sql.
"""
from alembic import op

revision = "0029_pm_template_work_category"
down_revision = "0028_dispatch_log_draft_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE pm_templates ADD COLUMN IF NOT EXISTS work_category TEXT;")
    op.execute("""
        UPDATE pm_templates SET work_category = CASE
                WHEN starts_with(name, 'Panel Washing') THEN 'Panel Washing'
                ELSE 'Vegetation/Pest Control' END
            WHERE work_category IS NULL;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE pm_templates DROP COLUMN IF EXISTS work_category;")
