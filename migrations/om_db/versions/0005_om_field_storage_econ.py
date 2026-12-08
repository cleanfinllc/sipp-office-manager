"""Wave 3: Storage economics + O&M field tables

Revision ID: 0005_om_field_storage_econ
Revises: 0004_billing_budget_contracts
"""
revision = "0005_om_field_storage_econ"
down_revision = "0004_billing_budget_contracts"

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

def upgrade():
    op.create_table("tariff_schedule",
        sa.Column("tariff_id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("utility", sa.Text),
        sa.Column("effective_date", sa.Date, nullable=False),
        sa.Column("season", sa.Text),
        sa.Column("tou_periods", JSONB, nullable=False, server_default="[]"),
        sa.Column("demand_charge_per_kw", sa.Float, server_default="0"),
        sa.Column("export_rate_per_kwh", sa.Float, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("llc_name", "effective_date", "season"),
    )
    op.create_table("dispatch_recommendation",
        sa.Column("rec_id", sa.Integer, primary_key=True),
        sa.Column("storage_id", sa.Integer, sa.ForeignKey("storage_registry.storage_id"), nullable=False),
        sa.Column("interval_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("target_soc_pct", sa.Float),
        sa.Column("est_value_usd", sa.Float),
        sa.Column("value_stack", JSONB),
        sa.Column("basis", sa.Text),
        sa.Column("realized_value_usd", sa.Float),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_dispatch_rec_storage", "dispatch_recommendation", ["storage_id", "interval_start"])
    op.create_table("sla_targets",
        sa.Column("sla_id", sa.Integer, primary_key=True),
        sa.Column("vendor_id", sa.Integer, sa.ForeignKey("vendor_contacts.vendor_id", ondelete="SET NULL")),
        sa.Column("contract_ref", sa.Integer),
        sa.Column("priority", sa.Text, nullable=False, server_default="normal"),
        sa.Column("response_hours", sa.Float),
        sa.Column("arrival_hours", sa.Float),
        sa.Column("resolution_hours", sa.Float),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_table("technicians",
        sa.Column("technician_id", sa.Integer, primary_key=True),
        sa.Column("vendor_id", sa.Integer, sa.ForeignKey("vendor_contacts.vendor_id", ondelete="SET NULL")),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("email", sa.Text),
        sa.Column("phone", sa.Text),
        sa.Column("skills", JSONB, server_default="[]"),
        sa.Column("certifications", JSONB, server_default="[]"),
        sa.Column("home_lat", sa.Float),
        sa.Column("home_lon", sa.Float),
        sa.Column("active", sa.Boolean, server_default=sa.text("TRUE")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_table("parts_inventory",
        sa.Column("part_id", sa.Integer, primary_key=True),
        sa.Column("sku", sa.Text),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("category", sa.Text),
        sa.Column("qty_on_hand", sa.Integer, server_default="0"),
        sa.Column("reorder_point", sa.Integer, server_default="0"),
        sa.Column("location", sa.Text),
        sa.Column("unit_cost", sa.Float),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_table("equipment_warranty",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("asset_kind", sa.Text, nullable=False),
        sa.Column("asset_ref", sa.Integer),
        sa.Column("serial_number", sa.Text),
        sa.Column("oem", sa.Text),
        sa.Column("warranty_start", sa.Date),
        sa.Column("warranty_end", sa.Date),
        sa.Column("terms_ref", sa.Integer),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_warranty_end", "equipment_warranty", ["warranty_end"])
    op.create_table("pm_schedule",
        sa.Column("pm_id", sa.Integer, primary_key=True),
        sa.Column("llc_name", sa.Text, nullable=False),
        sa.Column("task_name", sa.Text, nullable=False),
        sa.Column("frequency", sa.Text, nullable=False),
        sa.Column("next_due", sa.Date, nullable=False),
        sa.Column("assigned_to", sa.Text),
        sa.Column("completed", sa.Boolean, server_default=sa.text("FALSE")),
        sa.Column("completed_date", sa.Date),
        sa.Column("notes", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_pm_next_due", "pm_schedule", ["next_due"])

def downgrade():
    for t in ["pm_schedule", "equipment_warranty", "parts_inventory", "technicians",
              "sla_targets", "dispatch_recommendation", "tariff_schedule"]:
        op.drop_table(t)
