"""Alembic migration script template for finance_db."""
${message}

Revision = ${repr(up_revision)}
Revises = ${repr(down_revision | None)}
Create Date = ${repr(create_date)}
"""
from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

# revision identifiers, used by Alembic.
revision = ${repr(up_revision)}
down_revision = ${repr(down_revision | None)}
branch_labels = ${repr(branch_labels | None)}
depends_on = ${repr(depends_on | None)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}