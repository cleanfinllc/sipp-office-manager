"""Make curtailment_events idempotent.

The tracker inserted with a plain INSERT and the table had only a serial PK, so
re-running it over an overlapping window duplicated every event — and each
duplicate previously spawned a duplicate billing_adjustments row. It had not
bitten yet only because the three historical runs happened not to overlap.

The natural key is one event per site per day per detector. `source` is part of
it so a future detector (a real grid-curtailment signal, say) can record its own
event for a day the yield-gap screen already flagged.

Revision ID: 0017_curtailment_dedupe
Revises: 0016_incident_origin
"""
from __future__ import annotations

from alembic import op

revision: str = "0017_curtailment_dedupe"
down_revision = "0016_incident_origin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "uq_curtailment_site_ts_source",
        "curtailment_events",
        ["site_id", "start_ts", "source"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_curtailment_site_ts_source", table_name="curtailment_events")
