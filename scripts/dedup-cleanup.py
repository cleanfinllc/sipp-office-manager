"""
dedup-cleanup.py — One-time deduplication cleanup for production databases.

Finds and removes duplicate rows in:
  - ar_db.ppa_invoices     (same project_co + invoice_month + invoice_year + total_amount)
  - ap_db.invoices          (same vendor_name + invoice_date + invoice_number + amount_due)
  - om_db.incident_tracker  (same ae_site_name + ae_inverter_name, open incidents only;
                              also cross-format: same inverter_id, different name strings)

Safety:
  - Dry-run by default; pass --live to commit changes.
  - All changes in a single transaction per database; rolled back on any error.
  - O&M incidents: merges non-null fields from losers into winner before deleting.
  - Vendor-dispatched incidents with active Gmail threads are flagged for manual review.

Usage:
    python scripts/cloud-sql-proxy.py start
    python scripts/dedup-cleanup.py           # dry-run
    python scripts/dedup-cleanup.py --live    # commit changes
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import psycopg2
import psycopg2.extras

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.config_loader import tenant_project_id  # noqa: E402

# ── Connection ────────────────────────────────────────────────────────────────

DB_USER = "sipp_app"
from db.connection import cloud_sql_proxy_port  # noqa: E402

DB_PORT = cloud_sql_proxy_port()   # the production proxy, never 5432
PROJECT_ID = os.environ.get("PROJECT_ID") or tenant_project_id()

def _get_password() -> str:
    pw = os.environ.get("DB_PASSWORD", "").strip()
    if pw:
        return pw
    cmd = ["gcloud", "secrets", "versions", "access", "latest",
           "--secret", "db-password", "--project", PROJECT_ID]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"Cannot get DB password: {r.stderr.strip()}\nRun: python3 scripts/wsl2-gcloud-auth.py --adc")
    return r.stdout.strip()

def _open(db: str, pw: str):
    try:
        return psycopg2.connect(
            host="127.0.0.1", port=DB_PORT, user=DB_USER,
            password=pw, dbname=db, connect_timeout=10,
        )
    except psycopg2.OperationalError as e:
        sys.exit(f"Cannot connect to {db}: {e}\nIs the Cloud SQL proxy running? python scripts/cloud-sql-proxy.py start")

# ── Helpers ───────────────────────────────────────────────────────────────────

SEP = "-" * 72

def _print_header(title: str):
    print(f"\n{SEP}")
    print(f"  {title}")
    print(SEP)

def _nonnull_count(row: dict, cols: list[str]) -> int:
    return sum(1 for c in cols if row.get(c) is not None)

# ── Part 1: PPA Invoice Dedup ────────────────────────────────────────────────

def _delete_ppa_with_fk(cur, loser_ids: list[int], winner_map: dict[int, int]):
    """Delete loser PPA invoices, safely handling ar_matches and deposit_invoice_links FKs.

    For each loser, FK references are either reassigned to the winner (if winner
    doesn't already have one) or deleted (when winner already owns that slot,
    since ar_matches has a unique constraint on invoice_id).
    """
    for loser_id in loser_ids:
        winner_id = winner_map[loser_id]

        # ar_matches — unique constraint on invoice_id
        cur.execute("SELECT id FROM ar_matches WHERE invoice_id = %s", (loser_id,))
        loser_matches = [r[0] for r in cur.fetchall()]
        if loser_matches:
            cur.execute("SELECT id FROM ar_matches WHERE invoice_id = %s", (winner_id,))
            winner_has_match = cur.fetchone() is not None
            if winner_has_match:
                # Winner already has a row — delete the loser's match (duplicate)
                cur.execute("DELETE FROM ar_matches WHERE id = ANY(%s)", (loser_matches,))
                print(f"    FK: deleted ar_matches {loser_matches} (winner #{winner_id} already matched)")
            else:
                # Reassign loser's match to winner
                cur.execute(
                    "UPDATE ar_matches SET invoice_id=%s WHERE id = ANY(%s)",
                    (winner_id, loser_matches),
                )
                print(f"    FK: reassigned ar_matches {loser_matches} -> invoice #{winner_id}")

        # deposit_invoice_links — no unique constraint, reassign all
        cur.execute("SELECT id FROM deposit_invoice_links WHERE invoice_id = %s", (loser_id,))
        loser_links = [r[0] for r in cur.fetchall()]
        if loser_links:
            cur.execute(
                "UPDATE deposit_invoice_links SET invoice_id=%s WHERE id = ANY(%s)",
                (winner_id, loser_links),
            )
            print(f"    FK: reassigned deposit_invoice_links {loser_links} -> invoice #{winner_id}")

    cur.execute("DELETE FROM ppa_invoices WHERE id = ANY(%s)", (loser_ids,))

def _score_ppa(row: dict) -> int:
    score = 0
    if row.get("pdf_path"):
        score += 3
    if row.get("parse_status") == "ok":
        score += 2
    if row.get("kwh_usage") is not None:
        score += 1
    if row.get("effective_rate") is not None:
        score += 1
    return score

def dedup_ppa(pw: str, live: bool) -> int:
    _print_header("PPA Invoices — ar_db.ppa_invoices")
    conn = _open("ar_db", pw)
    cur  = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    cur.execute("""
        SELECT project_co, invoice_month, invoice_year, total_amount,
               array_agg(id ORDER BY id) AS ids
        FROM ppa_invoices
        GROUP BY project_co, invoice_month, invoice_year, total_amount
        HAVING COUNT(*) > 1
        ORDER BY project_co, invoice_year, invoice_month
    """)
    groups = cur.fetchall()
    print(f"  Duplicate groups found: {len(groups)}")

    to_delete: list[int] = []
    winner_map: dict[int, int] = {}  # loser_id -> winner_id
    for g in groups:
        ids = g["ids"]
        cur.execute("SELECT * FROM ppa_invoices WHERE id = ANY(%s)", (ids,))
        rows = {r["id"]: dict(r) for r in cur.fetchall()}
        scored = sorted(ids, key=lambda i: (_score_ppa(rows[i]), -i), reverse=True)
        winner_id = scored[0]
        loser_ids = scored[1:]
        print(f"\n  {g['project_co']} | {g['invoice_month']}/{g['invoice_year']} | ${g['total_amount']}")
        print(f"    [KEEP] id={winner_id}  score={_score_ppa(rows[winner_id])}  parse={rows[winner_id].get('parse_status')}  pdf={'yes' if rows[winner_id].get('pdf_path') else 'no'}")
        for lid in loser_ids:
            print(f"    [DEL]  id={lid}  score={_score_ppa(rows[lid])}  parse={rows[lid].get('parse_status')}  pdf={'yes' if rows[lid].get('pdf_path') else 'no'}")
            winner_map[lid] = winner_id
        to_delete.extend(loser_ids)

    print(f"\n  -> {len(to_delete)} row(s) to delete")
    if live and to_delete:
        _delete_ppa_with_fk(cur, to_delete, winner_map)
        conn.commit()
        print("  Deleted (committed)")
    elif to_delete:
        print("  (dry-run — no changes made)")
    cur.close()
    conn.close()
    return len(to_delete)

# ── Part 2: AP Invoice Dedup ──────────────────────────────────────────────────

_STATUS_PRIORITY = {
    "filed": 7, "approved": 6, "pending_approval": 5,
    "parsed": 4, "fetched": 3, "unrouted": 2, "error": 1,
}
_AP_ENRICH_COLS = [
    "filed_path", "vendor_folder", "vendor_match_score", "parsed_at",
    "filed_at", "billed_to_llc", "description", "invoice_number",
    "due_date", "gmail_thread_id", "gmail_message_id",
]

def _score_ap(row: dict) -> tuple[int, int]:
    status_score = _STATUS_PRIORITY.get(row.get("status", ""), 0)
    nonnull = _nonnull_count(row, _AP_ENRICH_COLS)
    return (status_score, nonnull)

def dedup_ap(pw: str, live: bool) -> int:
    _print_header("AP Invoices — ap_db.invoices")
    conn = _open("ap_db", pw)
    cur  = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    to_delete: list[int] = []
    total_groups = 0

    for label, where in [
        ("with invoice_number",
         "WHERE invoice_number IS NOT NULL AND invoice_number != ''"),
        # A row with no vendor or no amount is an unparsed document, not an
        # invoice: GROUP BY treats NULL = NULL, so every `review` row with
        # nothing extracted collapsed into one "duplicate" group (33 rows on
        # 2026-11-09, all distinct PDFs). Duplicates need an identity to share.
        ("without invoice_number",
         "WHERE (invoice_number IS NULL OR invoice_number = '') "
         "AND vendor_name IS NOT NULL AND amount_due IS NOT NULL AND invoice_date IS NOT NULL"),
    ]:
        if label == "with invoice_number":
            cur.execute(f"""
                SELECT vendor_name, invoice_date, invoice_number, amount_due,
                       array_agg(id ORDER BY id) AS ids
                FROM invoices {where} AND status <> 'deleted'
                GROUP BY vendor_name, invoice_date, invoice_number, amount_due
                HAVING COUNT(*) > 1
                ORDER BY vendor_name, invoice_date
            """)
        else:
            cur.execute(f"""
                SELECT vendor_name, invoice_date, amount_due,
                       array_agg(id ORDER BY id) AS ids
                FROM invoices {where} AND status <> 'deleted'
                GROUP BY vendor_name, invoice_date, amount_due
                HAVING COUNT(*) > 1
                ORDER BY vendor_name, invoice_date
            """)
        groups = cur.fetchall()
        print(f"\n  Groups ({label}): {len(groups)}")
        total_groups += len(groups)

        for g in groups:
            ids = g["ids"]
            cur.execute("SELECT * FROM invoices WHERE id = ANY(%s)", (ids,))
            rows = {r["id"]: dict(r) for r in cur.fetchall()}
            scored = sorted(ids, key=lambda i: (_score_ap(rows[i]), -i), reverse=True)
            winner_id = scored[0]
            loser_ids = scored[1:]
            inv_num = g.get("invoice_number", "(none)")
            print(f"\n  {str(g['vendor_name'])[:30]} | {g['invoice_date']} | inv#{inv_num} | ${g['amount_due']}")
            wr = rows[winner_id]
            print(f"    [KEEP] id={winner_id}  status={wr.get('status')}  filed_path={'yes' if wr.get('filed_path') else 'no'}")
            for lid in loser_ids:
                lr = rows[lid]
                print(f"    [DEL]  id={lid}  status={lr.get('status')}  filed_path={'yes' if lr.get('filed_path') else 'no'}")
            to_delete.extend(loser_ids)

    print(f"\n  Total duplicate groups: {total_groups}")
    print(f"  -> {len(to_delete)} row(s) to delete")
    if live and to_delete:
        # A status, never a DELETE: the row keeps its gmail_message_id so the
        # message is not re-ingested, and the receipt history stays whole.
        cur.execute(
            "UPDATE invoices SET status = 'deleted', "
            "error_message = COALESCE(error_message || ' | ', '') || 'duplicate (dedup-cleanup)', "
            "updated_at = NOW() WHERE id = ANY(%s)", (to_delete,))
        conn.commit()
        print("  Marked deleted (committed)")
    elif to_delete:
        print("  (dry-run — no changes made)")
    cur.close()
    conn.close()
    return len(to_delete)

# ── Part 3: O&M Incident Dedup ───────────────────────────────────────────────

_OM_MERGEABLE_COLS = [
    "ae_alert_id", "ae_site_numeric_id", "ae_hardware_numeric_id", "ae_device_type",
    "duration_at_detection", "priority", "daily_revenue_loss_usd",
    "revenue_at_risk_7day_usd", "avg_truck_roll_cost_usd", "vendor_id",
    "dispatch_email_sent_at", "gmail_thread_id", "gmail_message_id",
    "last_vendor_reply_at", "quote_amount_usd", "quote_detected_at",
    "approval_draft_created", "vendor_confirmed", "vendor_confirmed_at",
    "ae_normal_at", "local_site_avg_pct", "inverter_id",
]

_VENDOR_ACTIVE_STATUSES = {"DISPATCHED", "VENDOR_CONFIRMED", "PARTS_PENDING", "PENDING_CLOSEOUT"}

def _score_incident(row: dict) -> int:
    score = 0
    if row.get("ae_alert_id"):
        score += 5
    if row.get("status") in _VENDOR_ACTIVE_STATUSES:
        score += 4
    if row.get("daily_revenue_loss_usd") is not None:
        score += 3
    if row.get("gmail_thread_id"):
        score += 2
    if row.get("vendor_id") is not None:
        score += 2
    if row.get("priority"):
        score += 1
    if row.get("ae_normal_at"):
        score += 1
    return score

def _merge_and_delete_incidents(cur, winner_row: dict, loser_rows: list[dict],
                                 live: bool) -> list[str]:
    """Merge non-null loser fields into winner, append notes, then delete losers."""
    winner_id = winner_row["incident_id"]
    merged_fields: dict[str, Any] = {}
    merged_notes: list[str] = []

    for loser in loser_rows:
        lid = loser["incident_id"]
        for col in _OM_MERGEABLE_COLS:
            if winner_row.get(col) is None and loser.get(col) is not None:
                if col not in merged_fields:
                    merged_fields[col] = loser[col]
                    merged_notes.append(f"merged {col} from incident #{lid}")
        # Append loser notes
        if loser.get("notes"):
            merged_notes.append(f"[from #{lid}]: {loser['notes']}")

    actions = []
    if merged_fields:
        set_clause = ", ".join(f"{k}=%s" for k in merged_fields)
        vals = list(merged_fields.values()) + [winner_id]
        if live:
            cur.execute(
                f"UPDATE incident_tracker SET {set_clause}, updated_at=NOW() WHERE incident_id=%s",
                vals,
            )
        actions.append(f"merged {list(merged_fields.keys())}")

    if merged_notes:
        notes_append = " | ".join(merged_notes)
        if live:
            cur.execute(
                "UPDATE incident_tracker SET notes=COALESCE(notes||' | ','') || %s WHERE incident_id=%s",
                (notes_append, winner_id),
            )

    loser_ids = [l["incident_id"] for l in loser_rows]
    if live:
        # Close the duplicate, never DELETE it: om_scan_log, dispatch_log and
        # incident_evidence reference incident_id (the DELETE raised an FK
        # error on 2026-11-09 and aborted the run), and a closed ticket with
        # a note keeps the history of what was raised and when.
        cur.execute(
            "UPDATE incident_tracker SET status='CLOSED', closed_at=NOW()::text, "
            "notes=COALESCE(notes||' | ','') || %s, updated_at=NOW() "
            "WHERE incident_id = ANY(%s)",
            (f"Duplicate of #{winner_id} — merged and closed by dedup-cleanup", loser_ids),
        )
    actions.append(f"closed as duplicate {loser_ids}")
    return actions

def dedup_om(pw: str, live: bool) -> int:
    _print_header("O&M Incidents — om_db.incident_tracker")
    conn = _open("om_db", pw)
    cur  = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    processed_ids: set[int] = set()
    manual_review: list[str] = []
    total_deleted = 0
    total_groups = 0

    def _process_group(label: str, ids: list[int]):
        nonlocal total_deleted, total_groups
        if any(i in processed_ids for i in ids):
            return  # already handled in a prior pass
        processed_ids.update(ids)
        total_groups += 1

        cur.execute("SELECT * FROM incident_tracker WHERE incident_id = ANY(%s)", (ids,))
        rows = {r["incident_id"]: dict(r) for r in cur.fetchall()}
        scored = sorted(ids, key=lambda i: (_score_incident(rows[i]), -i), reverse=True)
        winner_id = scored[0]
        loser_ids = scored[1:]

        # Safety check: don't auto-merge if any loser has an active vendor thread
        for lid in loser_ids:
            lr = rows[lid]
            if lr.get("status") in _VENDOR_ACTIVE_STATUSES and lr.get("gmail_thread_id"):
                manual_review.append(
                    f"  MANUAL: {lr['ae_site_name']} | {lr['ae_inverter_name']} "
                    f"| incident #{lid} has active vendor thread (status={lr['status']}, "
                    f"thread={lr['gmail_thread_id']}) — skipped"
                )
                return

        wr = rows[winner_id]
        loser_rows = [rows[lid] for lid in loser_ids]
        print(f"\n  [{label}] {wr['ae_site_name'][:35]} | {wr['ae_inverter_name'][:30]}")
        print(f"    [KEEP]       #{winner_id}  status={wr.get('status')}  score={_score_incident(wr)}  alert={wr.get('ae_alert_id') or '-'}  revenue={wr.get('daily_revenue_loss_usd') or '-'}")
        for lr in loser_rows:
            print(f"    [MERGE+CLOSE]  #{lr['incident_id']}  status={lr.get('status')}  score={_score_incident(lr)}  name={lr.get('ae_inverter_name')}")
        actions = _merge_and_delete_incidents(cur, wr, loser_rows, live)
        print(f"    -> actions: {', '.join(actions)}")
        total_deleted += len(loser_ids)

    # Pass A: exact name duplicates (open only)
    cur.execute("""
        SELECT ae_site_name, ae_inverter_name,
               array_agg(incident_id ORDER BY incident_id) AS ids
        FROM incident_tracker
        WHERE status NOT IN ('CLOSED')
        GROUP BY ae_site_name, ae_inverter_name
        HAVING COUNT(*) > 1
        ORDER BY ae_site_name, ae_inverter_name
    """)
    exact_groups = cur.fetchall()
    print(f"\n  Pass A — exact name duplicates: {len(exact_groups)} groups")
    for g in exact_groups:
        _process_group("exact", g["ids"])

    # Pass B: cross-format duplicates (same inverter_id, open only)
    cur.execute("""
        SELECT inverter_id,
               array_agg(incident_id ORDER BY incident_id) AS ids
        FROM incident_tracker
        WHERE status NOT IN ('CLOSED') AND inverter_id IS NOT NULL
        GROUP BY inverter_id
        HAVING COUNT(*) > 1
        ORDER BY inverter_id
    """)
    xformat_groups = cur.fetchall()
    print(f"  Pass B — cross-format (inverter_id) duplicates: {len(xformat_groups)} groups")
    for g in xformat_groups:
        _process_group("cross-format", g["ids"])

    if manual_review:
        print(f"\n  WARNING: Manual review required ({len(manual_review)} incident(s)):")
        for m in manual_review:
            print(m)

    print(f"\n  Total groups processed: {total_groups}")
    print(f"  -> {total_deleted} incident(s) to delete")
    if live and total_deleted:
        conn.commit()
        print("  Merged + closed (committed)")
    elif total_deleted:
        print("  (dry-run — no changes made)")
    cur.close()
    conn.close()
    return total_deleted

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Deduplicate SIPP production databases")
    parser.add_argument("--live", action="store_true",
                        help="Commit changes (default: dry-run, no changes)")
    args = parser.parse_args()

    if args.live:
        print("LIVE MODE -- changes will be committed to the database")
    else:
        print("DRY-RUN MODE -- no changes will be made (pass --live to commit)")

    pw = _get_password()

    n_ppa = dedup_ppa(pw, args.live)
    n_ap  = dedup_ap(pw,  args.live)
    n_om  = dedup_om(pw,  args.live)

    print(f"\n{SEP}")
    print("  SUMMARY")
    print(SEP)
    print(f"  PPA invoices (ar_db):    {n_ppa} row(s) {'deleted' if args.live else 'to delete'}")
    print(f"  AP invoices (ap_db):     {n_ap} row(s) {'deleted' if args.live else 'to delete'}")
    print(f"  O&M incidents (om_db):   {n_om} incident(s) {'merged+deleted' if args.live else 'to merge+delete'}")
    total = n_ppa + n_ap + n_om
    if total == 0:
        print("  No duplicates found -- all databases are clean")
    elif not args.live:
        print(f"\n  Run with --live to commit {total} change(s)")
    else:
        print(f"\n  {total} total row(s) removed")
    print(SEP)

if __name__ == "__main__":
    main()
