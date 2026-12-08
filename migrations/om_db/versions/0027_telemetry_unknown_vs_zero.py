"""meter_trueup.logger_days and cf_daily_summary coverage columns.

Revision ID: 0027_telemetry_unknown_vs_zero
Revises: 0026_invoice_history_qbo_key

NOTE FOR THE INTEGRATOR: 0026 and 0028 are reserved for other workstreams, so
this revision's ``down_revision`` is the head of THIS branch (0025). Re-point it
at whichever revision is the om_db head when the branches are merged.

* ``meter_trueup.logger_days`` — how many days of logger telemetry sit behind
  ``logger_kwh``. A row with NO logger data used to be stored as variance 0 (a
  perfect match); variance is now NULL and ``logger_days`` says why.
* ``cf_daily_summary.energy_kwh`` / ``inverters_reporting`` — what the site
  actually reported, so the KPI job can leave the yield gap NULL when reporting
  capacity is below registry capacity instead of crediting a silent inverter
  with the site average.

Additive-and-idempotent, mirrored verbatim in db/schema_postgres.sql.
"""
from alembic import op

revision = "0027_telemetry_unknown_vs_zero"
down_revision = "0026_invoice_history_qbo_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE meter_trueup ADD COLUMN IF NOT EXISTS logger_days INTEGER")
    op.execute("ALTER TABLE cf_daily_summary ADD COLUMN IF NOT EXISTS energy_kwh DOUBLE PRECISION")
    op.execute("ALTER TABLE cf_daily_summary ADD COLUMN IF NOT EXISTS inverters_reporting INTEGER")


def downgrade() -> None:
    op.execute("ALTER TABLE cf_daily_summary DROP COLUMN IF EXISTS inverters_reporting")
    op.execute("ALTER TABLE cf_daily_summary DROP COLUMN IF EXISTS energy_kwh")
    op.execute("ALTER TABLE meter_trueup DROP COLUMN IF EXISTS logger_days")
