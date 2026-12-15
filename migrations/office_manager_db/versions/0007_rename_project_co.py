"""Rename llc_name -> project_co across all tables (Project Co terminology).

Revision ID: 0007_rename_project_co
Revises: 0006_user_portfolio_roles
"""
from alembic import op

revision = "0007_rename_project_co"
down_revision = "0006_user_portfolio_roles"
branch_labels = None
depends_on = None


def _rename_all(from_col: str, to_col: str) -> None:
    # Idempotent: renames the column on every public table that still has it;
    # a no-op on fresh schemas already built with the target name.
    op.execute(
        "DO $$\n"
        "DECLARE r record;\n"
        "BEGIN\n"
        "  FOR r IN SELECT table_name FROM information_schema.columns\n"
        "           WHERE table_schema='public' AND column_name='" + from_col + "'\n"
        "  LOOP\n"
        "    EXECUTE 'ALTER TABLE ' || quote_ident(r.table_name) ||\n"
        "            ' RENAME COLUMN " + from_col + " TO " + to_col + "';\n"
        "  END LOOP;\n"
        "END $$;"
    )


def upgrade() -> None:
    _rename_all("llc_name", "project_co")


def downgrade() -> None:
    _rename_all("project_co", "llc_name")
