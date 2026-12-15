"""invoices.content_sha256 + intake_note, and ISO-8601 email_received_at.

Revision ID: 0005_intake_dedup_and_iso_dates
Revises: 0004_historical_paid

* ``content_sha256`` — hash of the attachment bytes. Step 1 deduplicated on
  filename plus sender domain, so a vendor who sends ``Invoice.pdf`` monthly
  lost November while October was pending; the hash is the real key. Existing
  rows keep NULL (their bytes would have to be re-read from Drive) and are
  covered by Step 2's vendor + invoice-number check.
* ``intake_note`` — a human-readable annotation (same filename as another
  invoice, "Needs review: could not read the amount").
* ``email_received_at`` is TEXT and held RFC-2822 strings in some rows and ISO
  in others, which broke a ``::date`` cast on 2026-11-09. Rows that do not start
  with an ISO date are rewritten to ISO-8601 UTC; a value that cannot be parsed
  becomes NULL (cast-safe) — this step never fails the migration over data.

Additive-and-idempotent, mirrored in db/schema_postgres.sql.
"""
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import sqlalchemy as sa
from alembic import op

revision = "0005_intake_dedup_and_iso_dates"
down_revision = "0004_historical_paid"
branch_labels = None
depends_on = None

_SQL = """
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS content_sha256 TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS intake_note TEXT;
CREATE INDEX IF NOT EXISTS idx_invoices_content_sha256 ON invoices(content_sha256);
"""

_ISO_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}")


def to_iso(value):
    """ISO-8601 UTC for an RFC-2822 or ISO-ish string; None if unreadable."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def normalise_received_at(bind) -> int:
    """Rewrite every non-ISO ``email_received_at``; returns rows touched."""
    rows = bind.execute(sa.text(
        "SELECT id, email_received_at FROM invoices "
        "WHERE email_received_at IS NOT NULL AND email_received_at !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'"
    )).fetchall()
    for row in rows:
        bind.execute(
            sa.text("UPDATE invoices SET email_received_at = :v WHERE id = :i"),
            {"v": to_iso(row[1]), "i": row[0]},
        )
    return len(rows)


def upgrade() -> None:
    op.execute(_SQL)
    if op.get_context().as_sql:      # offline --sql mode has no connection to read
        return
    normalise_received_at(op.get_bind())


def downgrade() -> None:
    # The ISO rewrite is not reversible (and ISO is what every reader wants);
    # only the additive columns are dropped.
    op.execute("DROP INDEX IF EXISTS idx_invoices_content_sha256;"
               "ALTER TABLE invoices DROP COLUMN IF EXISTS intake_note;"
               "ALTER TABLE invoices DROP COLUMN IF EXISTS content_sha256;")
