"""Reconcile slb_schedule + covenants with the canonical finance DDL.

Revision ID: 0005_slb_covenants_reconcile
Revises: 0004_asset_terms_reconcile

0004 reconciled sale_leasebacks / tax_equity_partnerships / debt_instruments but
left the two tables whose 0001 shape differs MOST from
db/schema/schema_finance_db.sql:

  slb_schedule  0001: payment_date, payment_amount, principal_portion,
                      interest_portion, remaining_balance
                canonical: period_no, due_date, rent_due, interest_component,
                      principal_component, paid, paid_date
  covenants     0001: instrument_id NOT NULL, no project_co/operator/
                      source_document

An alembic-built database therefore could not accept the writes the running code
emits: `_regenerate_schedules` INSERTs the canonical slb_schedule columns, and
`_apply_covenant` INSERTs `project_co`. Both would fail with UndefinedColumn.
Nothing has hit this because `docker/init-db.sh` mounts the split schema files
and never runs alembic — which is precisely how the divergence survived: a
definition nothing executes cannot fail. The next person to run alembic (a fresh
cloud deploy, a restore drill) inherits a database the app cannot write to.

ADDITIVE ONLY, matching 0004's contract:
  - new columns are ADD COLUMN IF NOT EXISTS, so this is a no-op on a
    schema-file-built database that already has them;
  - legacy columns are never dropped or renamed, but their NOT NULL is relaxed
    so a canonical INSERT (which does not mention them) can succeed;
  - covenants.instrument_id loses NOT NULL and gains the canonical
    one-of-two-owners CHECK, which is the fix that let sale-leaseback SPVs hold
    covenants at all.
"""
from alembic import op

revision = "0005_slb_covenants_reconcile"
down_revision = "0004_asset_terms_reconcile"
branch_labels = None
depends_on = None


def _add(table: str, col: str, ddl: str) -> None:
    op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")


def _drop_not_null(table: str, col: str) -> None:
    """Relax a legacy NOT NULL so canonical INSERTs that omit it succeed.

    Wrapped: the column does not exist on a schema-file-built database, and
    ALTER COLUMN has no IF EXISTS form.
    """
    op.execute(
        f"DO $$ BEGIN "
        f"  IF EXISTS (SELECT 1 FROM information_schema.columns "
        f"             WHERE table_name='{table}' AND column_name='{col}') THEN "
        f"    ALTER TABLE {table} ALTER COLUMN {col} DROP NOT NULL; "
        f"  END IF; "
        f"END $$;"
    )


def upgrade() -> None:
    # ── slb_schedule: canonical columns ──────────────────────────────────────
    _add("slb_schedule", "period_no", "INTEGER")
    _add("slb_schedule", "due_date", "DATE")
    _add("slb_schedule", "rent_due", "DOUBLE PRECISION")
    _add("slb_schedule", "interest_component", "DOUBLE PRECISION DEFAULT 0")
    _add("slb_schedule", "principal_component", "DOUBLE PRECISION DEFAULT 0")
    _add("slb_schedule", "paid", "BOOLEAN DEFAULT FALSE")
    _add("slb_schedule", "paid_date", "DATE")
    # The 0001 payment_date is NOT NULL; a canonical INSERT never supplies it.
    _drop_not_null("slb_schedule", "payment_date")

    # Backfill the canonical columns from any legacy rows so history survives
    # the shape change instead of silently reading as empty.
    #
    # `WHERE due_date IS NULL` selects exactly the pre-migration rows (due_date
    # has no default, so only a legacy row can be NULL there). For those rows
    # the LEGACY value wins: interest_component/principal_component were added
    # with DEFAULT 0, so every existing row already holds 0 rather than NULL and
    # a COALESCE(new, legacy) would keep the 0 and silently discard the real
    # split — the schedule would still balance to the right total rent while
    # reporting every payment as 100% principal.
    op.execute(
        "DO $$ BEGIN "
        "  IF EXISTS (SELECT 1 FROM information_schema.columns "
        "             WHERE table_name='slb_schedule' AND column_name='payment_date') THEN "
        "    UPDATE slb_schedule SET "
        "      due_date = COALESCE(due_date, payment_date), "
        "      rent_due = COALESCE(rent_due, payment_amount), "
        "      principal_component = COALESCE(principal_portion, principal_component), "
        "      interest_component = COALESCE(interest_portion, interest_component) "
        "    WHERE due_date IS NULL; "
        "  END IF; "
        "END $$;"
    )
    # period_no orders the schedule; derive it per lease from the due dates.
    op.execute(
        "DO $$ BEGIN "
        "  IF EXISTS (SELECT 1 FROM slb_schedule WHERE period_no IS NULL) THEN "
        "    UPDATE slb_schedule s SET period_no = n.rn FROM ("
        "      SELECT id, ROW_NUMBER() OVER (PARTITION BY slb_id ORDER BY due_date) AS rn "
        "      FROM slb_schedule) n "
        "    WHERE s.id = n.id AND s.period_no IS NULL; "
        "  END IF; "
        "END $$;"
    )

    # ── covenants: an entity may own a covenant without a debt instrument ────
    _add("covenants", "project_co", "TEXT")
    _add("covenants", "operator", "TEXT DEFAULT '>='")
    _add("covenants", "source_document", "TEXT")
    _drop_not_null("covenants", "instrument_id")
    op.execute(
        "DO $$ BEGIN "
        "  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_covenant_owner') THEN "
        "    ALTER TABLE covenants ADD CONSTRAINT ck_covenant_owner "
        "      CHECK ((instrument_id IS NOT NULL) OR (project_co IS NOT NULL)); "
        "  END IF; "
        "END $$;"
    )
    op.execute("CREATE INDEX IF NOT EXISTS covenants_project_co_idx "
               "ON covenants (project_co)")
    op.execute("CREATE INDEX IF NOT EXISTS slb_schedule_slb_id_period_no_idx "
               "ON slb_schedule (slb_id, period_no)")


def downgrade() -> None:
    # Additive reconciliation is intentionally NOT reverted: dropping these
    # columns would discard rows written in the canonical shape, and relaxing a
    # NOT NULL cannot be re-tightened without knowing the legacy rows are clean.
    pass
