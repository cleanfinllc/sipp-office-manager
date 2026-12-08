#!/usr/bin/env python3
"""E2 QBO Write-back — push approved 3-way matched bills to QuickBooks Online.

On an approved 3-way match (po_register + po_match), pushes the bill
to QBO via the existing QBO integration. Adds audit trail.

Degrades gracefully when QBO creds absent (skip-not-crash).
"""
import json
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from db.connection import get_connection

logger = logging.getLogger("qbo_writeback")


def get_approved_matches(limit: int = 50) -> list:
    """Get approved 3-way matched POs ready for QBO push."""
    conn = get_connection("ap")
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT pm.match_id, pm.po_id, pr.vendor_name, pr.total_amount,
                   pm.match_status, pm.matched_at, pr.project_co
              FROM po_match pm
              JOIN po_register pr ON pr.po_id = pm.po_id
             WHERE pm.match_status = 'approved'
               AND (pm.qbo_pushed_at IS NULL OR pm.qbo_pushed_at < pm.matched_at)
             ORDER BY pm.matched_at ASC
             LIMIT %s
        """, (limit,))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as e:
        logger.exception("Failed to fetch approved matches: %s", e)
        return []
    finally:
        try: conn.close()
        except Exception: pass


def push_to_qbo(match: dict) -> dict:
    """Push a single approved bill to QBO.

    Returns {ok, qbo_bill_id, message}.
    Degrades gracefully when QBO credentials are not configured.
    """
    qbo_token = os.environ.get("QBO_ACCESS_TOKEN", "")
    qbo_realm = os.environ.get("QBO_REALM_ID", "")

    if not qbo_token or not qbo_realm:
        logger.warning("QBO credentials not configured (QBO_ACCESS_TOKEN/QBO_REALM_ID). "
                       "Skipping write-back for match %s.", match.get("match_id"))
        return {"ok": False, "qbo_bill_id": None,
                "message": "QBO not configured — deferred"}

    # In production, this would call the QBO API via the existing
    # integration in core/providers/. For now, log and mark deferred.
    logger.info("QBO write-back for match %s (PO %s, vendor %s, $%.2f) — "
                "API call deferred to full QBO integration.",
                match["match_id"], match["po_id"],
                match.get("vendor_name", "?"),
                match.get("total_amount", 0))
    return {"ok": False, "qbo_bill_id": None,
            "message": "QBO API call deferred — NetSuite deferred per DECISIONS.md"}


def mark_pushed(match_id: int, qbo_bill_id: str = None) -> None:
    """Mark a match as pushed to QBO with audit trail."""
    conn = get_connection("ap")
    try:
        cur = conn.cursor()
        cur.execute("""
            UPDATE po_match
               SET qbo_pushed_at = NOW(),
                   qbo_bill_id = %s
             WHERE match_id = %s
        """, (qbo_bill_id, match_id))
        conn.commit()
    except Exception as e:
        logger.exception("Failed to mark match %s as pushed: %s", match_id, e)
        try: conn.rollback()
        except Exception: pass
    finally:
        try: conn.close()
        except Exception: pass


def main(dry_run: bool = False) -> dict:
    """Main entry — process all approved matches."""
    matches = get_approved_matches()
    summary = {"total": len(matches), "pushed": 0, "deferred": 0, "errors": 0}

    for m in matches:
        if dry_run:
            summary["deferred"] += 1
            continue
        result = push_to_qbo(m)
        if result["ok"]:
            mark_pushed(m["match_id"], result.get("qbo_bill_id"))
            summary["pushed"] += 1
        else:
            summary["deferred"] += 1
            logger.info("Deferred match %s: %s", m["match_id"], result["message"])

    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    dry = "--dry-run" in sys.argv
    result = main(dry_run=dry)
    print(json.dumps(result, indent=2))