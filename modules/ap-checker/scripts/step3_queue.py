"""
step3_queue.py — DEPRECATED no-op stage.

Historically this step flipped invoices from status='parsed' to 'pending_approval'.
Step 2 now sets 'pending_approval' directly on successful parse, so this stage
has nothing to do. It is preserved as a no-op so existing CLI/cron invocations
(`--queue-only`) and any external callers do not break. May be removed in a
future release after one cycle of deprecation.

Usage:
    python scripts/step3_queue.py [--invoice-id N] [--dry-run]
"""

import argparse
import json
import structlog
import sys

from _common import ap_config_path
from db_init import init_db, open_db, save_db

logger = structlog.get_logger(__name__)

def queue_approval(config: dict, invoice_id: int = None, dry_run: bool = False) -> int:
    """No-op kept for back-compat. Sweeps any straggling 'parsed' rows to
    'pending_approval' in case an older step-2 left some behind. Returns
    the count of rows swept (typically 0)."""
    init_db(config)
    conn, dest_db, tmp_db = open_db(config)

    if invoice_id:
        rows = conn.execute(
            "SELECT id FROM invoices WHERE id = ? AND status = 'parsed'",
            (invoice_id,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM invoices WHERE status = 'parsed'"
        ).fetchall()

    count = len(rows)
    if count == 0:
        logger.info("queue-approval is a no-op now (step 2 sets pending_approval directly)")
        conn.close()
        return 0

    logger.info("Sweeping %d straggling 'parsed' invoice(s) to pending_approval", count)
    if not dry_run:
        for r in rows:
            conn.execute(
                "UPDATE invoices SET status='pending_approval' WHERE id=?",
                (r["id"],)
            )
        save_db(conn, dest_db, tmp_db)
    else:
        conn.close()
    return count

def main():
    parser = argparse.ArgumentParser(
        description="Step 3 (DEPRECATED no-op) — folded into step 2"
    )
    parser.add_argument("--invoice-id", type=int)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--config", default=ap_config_path())
    args = parser.parse_args()

    with open(args.config) as f:
        config = json.load(f)

    n = queue_approval(config, invoice_id=args.invoice_id, dry_run=args.dry_run)
    sys.exit(0 if n >= 0 else 1)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
