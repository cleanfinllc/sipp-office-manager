"""B3 — saved BESS sizing scenarios (office_manager_db).

Revision ID: 0002_bess_scenarios
Revises: 0001_omgr_baseline
Create Date: 2026-06-09

Idempotent: CREATE TABLE IF NOT EXISTS so it is safe on existing databases.
"""
from __future__ import annotations

from alembic import op

revision = "0002_bess_scenarios"
down_revision = "0001_omgr_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS bess_scenarios (
            id             SERIAL PRIMARY KEY,
            llc_name       TEXT,
            name           TEXT NOT NULL,
            inputs         JSONB NOT NULL DEFAULT '{}',
            outputs        JSONB NOT NULL DEFAULT '{}',
            created_by     TEXT,
            created_at     TIMESTAMPTZ DEFAULT NOW()
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS bess_scenarios;")
