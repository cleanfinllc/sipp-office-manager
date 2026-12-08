"""Add warranty_soh_floor_pct to storage_registry.

Revision ID: 0007_storage_warranty_soh
Revises: 0006_monitoring_accounting
"""
revision = "0007_storage_warranty_soh"
down_revision = "0006_monitoring_accounting"

from alembic import op
import sqlalchemy as sa


def upgrade() -> None:
    op.add_column(
        "storage_registry",
        sa.Column("warranty_soh_floor_pct", sa.Double, server_default="80", nullable=True),
    )


def downgrade() -> None:
    op.drop_column("storage_registry", "warranty_soh_floor_pct")