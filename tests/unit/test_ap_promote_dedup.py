"""A manually-imported / manually-promoted AP invoice must not coexist with the
same invoice ingested from Gmail.

OPEN_WORK.md item 3. Manual inbox import (ap.py inbox-import) and Gmail fetch
(step1_fetch) create rows with different provenances — 'manual:<hash>' vs a real
gmail message id — so a copy created on one path is invisible to the other
path's dedup keys. Observed live 2026-08-05: Panel Polishers existed twice.

Both directions must be guarded:
  1. promoting checks for an existing active row for the same attachment, and
  2. the Gmail path recognises a `manual:` row for the same document — scoped to
     the same vendor, so a generically-named invoice.pdf from a different vendor
     is not silently dropped.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AP_BLUEPRINT = ROOT / "dashboard" / "blueprints" / "ap.py"
STEP1 = ROOT / "modules" / "ap-checker" / "scripts" / "step1_fetch.py"

import sys  # noqa: E402

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "modules" / "ap-checker" / "scripts"))
import _common  # noqa: E402

_ALL_STATUSES = {"fetched", "parsed", "pending_approval", "approved", "error", "review",
                 "filed", "paid", "dismissed", "deleted", "unrouted"}
_ACTIVE_IS_OLD_COMPLEMENT = (
    set(_common.ACTIVE_STATUSES)
    == _ALL_STATUSES - {"dismissed", "unrouted", "filed", "paid", "deleted"})


def test_promote_checks_for_an_existing_active_row():
    """Before promoting, the Review-Queue path must look for an active row with
    the same attachment filename and refuse to create a duplicate. The row being
    promoted itself (status='review') must be excluded IN SQL — the old post-hoc
    Python `dup['id'] != invoice_id` check raced an unordered fetchone() and
    could silently pass."""
    src = AP_BLUEPRINT.read_text()
    # One implementation behind the per-row button AND the bulk bar
    # (2026-12-11): both routes must call it, or the guard could exist on one
    # path only.
    assert "def _reclassify_review_row(" in src
    for route in ("def api_ap_review_reclassify(", "def api_ap_review_bulk("):
        body = src.split(route, 1)[1].split("\n@ap_bp.route", 1)[0]
        assert "_reclassify_review_row(conn" in body, f"{route} bypasses the shared helper"
    assert "SELECT id, status, gmail_message_id FROM invoices" in src
    assert "WHERE attachment_filename = %s" in src
    # Derived from the status sets (D6) rather than hand-typed: "active" is
    # exactly what the old NOT IN (dismissed, unrouted, filed, paid, deleted)
    # list selected.
    assert "AND status IN {sql_in(ACTIVE_STATUSES)}" in src
    assert _ACTIVE_IS_OLD_COMPLEMENT
    # Self-row exclusion must live in the SQL, deterministically
    assert "AND id <> %s" in src
    assert "dup[\"id\"] != invoice_id" not in src, (
        "the post-hoc Python id check was a race; exclusion belongs in the SQL"
    )
    assert "not promoting a duplicate" in src


def test_promote_returns_conflict_on_duplicate():
    """A duplicate promote is a 409, not a silent success."""
    src = AP_BLUEPRINT.read_text()
    assert "409" in src
    assert "\"ok\": False" in src


def test_gmail_intake_recognises_manual_rows_scoped_to_vendor():
    """The Gmail dedup must also match a manual: row for the same attachment,
    but ONLY for the same vendor — an unscopped attachment_filename match makes
    two vendors' generically-named invoice.pdf collide, labels the message
    Completed, and drops the real invoice from the queue forever."""
    src = STEP1.read_text()
    assert "gmail_message_id LIKE 'manual:%'" in src
    assert "vendor_name = %s" in src, (
        "the manual arm must be scoped to the resolved vendor"
    )
    assert "email_sender ILIKE %s" in src
    assert "AND status IN {sql_in(ACTIVE_STATUSES)}" in src
    assert "skip-dup" in src
    assert "logger.warning" in src, (
        "a dedup skip that permanently labels a message Completed must be a "
        "warning, not info — a lost invoice is exactly the 23-of-29 starvation "
        "shape from CLAUDE.md"
    )


def test_manual_rows_still_require_active_status():
    """A terminal manual: row (dismissed/filed) does not block a fresh Gmail
    import — the guard only protects against duplicate ACTIVE pipeline rows."""
    src = STEP1.read_text()
    assert "status IN {sql_in(ACTIVE_STATUSES)}" in src
    src_ap = AP_BLUEPRINT.read_text()
    assert "status IN {sql_in(ACTIVE_STATUSES)}" in src_ap
    assert _ACTIVE_IS_OLD_COMPLEMENT
    for terminal in ("dismissed", "unrouted", "filed", "paid", "deleted"):
        assert terminal not in _common.ACTIVE_STATUSES
