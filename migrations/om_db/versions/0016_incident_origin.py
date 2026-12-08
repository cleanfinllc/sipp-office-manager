"""Add origin + work_category to incident_tracker.

Incidents have always come from AlsoEnergy telemetry, so every column is
AE-shaped. Site issues reported by a vendor (wasp nest, weeds, blocked access)
have no alert, no inverter and no generation loss, but they need the same
lifecycle: dispatch, quote, approval, closeout, invoice reconciliation.

Rather than duplicate that machinery in a second table, incidents gain an
origin dimension. `work_category` maps to vendor_contacts.specialty so the
existing vendor routing picks the right contractor.

Revision ID: 0016_incident_origin
Revises: 0013_rename_project_co
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision: str = "0016_incident_origin"
down_revision = "0013_rename_project_co"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("incident_tracker",
                  sa.Column("origin", sa.Text(), server_default="alsoenergy"))
    op.add_column("incident_tracker", sa.Column("work_category", sa.Text()))
    # Provenance for vendor-reported issues: which message created the ticket.
    op.add_column("incident_tracker", sa.Column("report_message_id", sa.Text()))
    op.add_column("incident_tracker", sa.Column("reported_by", sa.Text()))

    op.create_index("ix_incident_origin", "incident_tracker", ["origin"])
    # One ticket per source email, so a re-scan cannot duplicate it.
    op.create_index("ux_incident_report_msg", "incident_tracker",
                    ["report_message_id"], unique=True,
                    postgresql_where=sa.text("report_message_id IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("ux_incident_report_msg", table_name="incident_tracker")
    op.drop_index("ix_incident_origin", table_name="incident_tracker")
    op.drop_column("incident_tracker", "reported_by")
    op.drop_column("incident_tracker", "report_message_id")
    op.drop_column("incident_tracker", "work_category")
    op.drop_column("incident_tracker", "origin")
