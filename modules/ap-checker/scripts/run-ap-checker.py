"""
run_ap_checker.py — Master orchestrator for the AP Checker pipeline.

Runs steps 1 -> 2 -> 3 -> 4 -> 5 in sequence, logs each step, and sends a daily summary
email to the admin with current AP aging.

Usage:
    python scripts/run_ap_checker.py [options]

Step flags (run only that step):
    --fetch-only        Step 1 only
    --parse-only        Step 2 only
    --queue-only        Step 3 only
    --closeout-only     Step 4 only
    --audit-only        Step 5 only (filing audit: proposals for a person)

Utility flags:
    --retry-errors      Re-attempt all error-state invoices in steps 2/3
    --reparse-invoice N Re-parse invoice with DB id=N
    --status            Print current AP status table and exit
    --open              List all open (unpaid) invoices and exit
    --list-vendors      List all known invoices vendor folders and exit
    --no-summary        Skip the daily summary email
    --dry-run           Preview actions; no files moved, no labels changed, no tasks created
"""

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ── Path + storage setup (auto-handled by _common) ────────────────────────────
from _common import (PROJECT_ROOT, REPO_ROOT, ap_config_path, get_or_default_store,
                     OPEN_STATUSES, sql_in)

# AP Checker uses token-ap.json which has both Gmail and Drive scopes (set up via
# setup-auth.py). Point GDriveFileStore at this token so uploads go through the
# OAuth user credential rather than the SA key (which has no Drive storage quota).
_ap_token = os.path.join(REPO_ROOT, "credentials", "token-ap.json")
if os.path.exists(_ap_token) and not os.getenv("GDRIVE_OAUTH_TOKEN_FILE"):
    os.environ["GDRIVE_OAUTH_TOKEN_FILE"] = _ap_token

from db_init import open_db

# ── Logging setup ─────────────────────────────────────────────────────────────

def setup_logging(config: dict) -> tuple:
    logs_dir = os.path.join(PROJECT_ROOT, config["paths"].get("logs_dir", "logs"))
    os.makedirs(logs_dir, exist_ok=True)
    log_file = os.path.join(logs_dir, f"{datetime.now().strftime('%Y-%m-%d')}_ap_checker.log")

    fmt = "%(asctime)s %(levelname)-8s %(message)s"
    datefmt = "%H:%M:%S"

    return logging.getLogger("ap_checker"), log_file

# ── Summary email ─────────────────────────────────────────────────────────────

def _aging_html(conn) -> str:
    """Build an HTML aging table from the invoices DB."""
    today = datetime.now().date()

    rows = conn.execute(f"""
        SELECT
            vendor_name,
            invoice_number,
            amount_due,
            currency,
            due_date,
            billed_to_llc,
            status,
            inbox_path,
            filed_path,
            fetched_at
        FROM invoices
        WHERE status IN {sql_in(OPEN_STATUSES)}
        ORDER BY due_date ASC NULLS LAST, vendor_name
    """).fetchall()

    if not rows:
        return "<p>✅ No open invoices — AP is clean.</p>"

    html_rows = []
    for r in rows:
        due = r["due_date"]
        if due:
            try:
                due_dt = datetime.strptime(due, "%Y-%m-%d").date()
                days = (due_dt - today).days
                if days < 0:
                    age_str = f'<span style="color:red;font-weight:bold">OVERDUE {abs(days)}d</span>'
                elif days == 0:
                    age_str = '<span style="color:orange;font-weight:bold">DUE TODAY</span>'
                elif days <= 7:
                    age_str = f'<span style="color:orange">{days}d</span>'
                else:
                    age_str = f"{days}d"
            except Exception:
                age_str = due or "—"
        else:
            age_str = "—"

        amount = f"${r['amount_due']:,.2f}" if r["amount_due"] else "—"
        status_badge = {
            "fetched": "🔵 Fetched",
            "parsed": "🟡 Parsed",
            "pending_approval": "🟠 Pending Approval",
            "approved": "🟢 Approved",
            "filed": "✅ Filed",
            "unrouted": "🟣 Unrouted",
            "dismissed": "⚫ Dismissed",
            "review": "🟤 Review",
            "paid": "💚 Paid",
            "deleted": "⚪ Deleted",
            "error": "🔴 Error",
        }.get(r["status"], r["status"])

        html_rows.append(f"""
        <tr>
          <td>{r['vendor_name'] or '—'}</td>
          <td>{r['invoice_number'] or '—'}</td>
          <td style="text-align:right">{amount}</td>
          <td>{age_str}</td>
          <td>{r['billed_to_llc'] or '—'}</td>
          <td>{status_badge}</td>
        </tr>""")

    return f"""
    <table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:13px">
      <thead style="background:#f0f0f0">
        <tr>
          <th>Vendor</th><th>Invoice #</th><th>Amount</th>
          <th>Due / Age</th><th>LLC</th><th>Status</th>
        </tr>
      </thead>
      <tbody>{"".join(html_rows)}</tbody>
    </table>
    """

def send_summary_email(config: dict, step_results: dict, logger: logging.Logger, log_file: str = None):
    """Send a daily HTML AP summary to the admin."""
    try:
        # Backlog W9.4: provider construction honours the tenant.json backend
        # switch instead of the raw get_email_client(...)._svc Gmail pin.
        from core.providers.mail import get_mail_provider
        provider = get_mail_provider(purpose="ap")

        # Pull DB summary
        conn, dest_db, tmp_db = open_db(config)
        totals = conn.execute("""
            SELECT status, COUNT(*) n, SUM(amount_due) total
            FROM invoices GROUP BY status
        """).fetchall()
        aging_html = _aging_html(conn)
        conn.close()

        total_open = sum(r["n"] for r in totals if r["status"] in OPEN_STATUSES)
        total_open_amt = sum((r["total"] or 0) for r in totals if r["status"] in OPEN_STATUSES)

        now_str = datetime.now().strftime("%B %d, %Y %H:%M")
        subject = internal_subject(f"AP Checker — {datetime.now().strftime('%B %d, %Y')}")

        step_html = "".join(
            f"<li>Step {k}: {v}</li>" for k, v in step_results.items()
        )

        # Read run log (truncate to last ~80 lines / 6 KB so large batches don't bloat the email)
        log_html = ""
        if log_file:
            try:
                from pathlib import Path as _Path
                log_lines = _Path(log_file).read_text(encoding="utf-8", errors="replace").splitlines()
                tail = log_lines[-80:]
                log_content = "\n".join(tail)
                if len(log_content) > 6000:
                    log_content = "…(truncated)…\n" + log_content[-6000:]
                truncated_hint = ""
                if len(log_lines) > 80:
                    truncated_hint = (
                        f'<p style="font-size:11px;color:#888;margin:0 0 4px 0">'
                        f"Showing last 80 of {len(log_lines)} log lines.</p>"
                    )
                log_html = f"""
        <h3>Run Log</h3>
        {truncated_hint}<pre style="background:#f8f8f8;padding:12px;border:1px solid #ddd;font-size:11px;
                    font-family:monospace;white-space:pre-wrap;max-height:500px;overflow-y:auto">{log_content}</pre>"""
            except Exception:
                pass

        body_html = f"""
        <html><body style="font-family:Arial,sans-serif;font-size:14px;color:#222">
        <h2 style="color:#1a4e8a">AP Checker Summary</h2>
        <p>{now_str}</p>

        <h3>This Run</h3>
        <ul>{step_html}</ul>

        <h3>Open AP ({total_open} invoices | ${total_open_amt:,.2f} total)</h3>
        {aging_html}
        {log_html}

        <p style="color:#888;font-size:12px;margin-top:24px">
          Sent automatically by AP Checker. Approve pending invoices in the AP Console dashboard.
        </p>
        </body></html>
        """

        # send_message applies internal_subject() (idempotent — subject already
        # prefixed above) and carries the HTML body structurally (W9.3).
        provider.send_message(
            to=config["notifications"]["summary_to"],
            subject=subject,
            body="AP Checker summary — see HTML.",
            html_body=body_html,
            from_addr=config["notifications"].get("summary_from"),
        )
        logger.info("Daily summary email sent to %s", config["notifications"]["summary_to"])

    except Exception as exc:
        logger.warning("Could not send summary email: %s", exc)

# ── Status / utility commands ─────────────────────────────────────────────────

def print_status(config: dict):
    conn, dest_db, tmp_db = open_db(config)
    rows = conn.execute("""
        SELECT status, COUNT(*) n, SUM(amount_due) total
        FROM invoices GROUP BY status ORDER BY status
    """).fetchall()
    conn.close()

    print(f"\n{'Status':<16} {'Count':>6} {'Total $':>12}")
    print("-" * 38)
    for r in rows:
        total = f"${r['total']:,.2f}" if r["total"] else "    —"
        print(f"{r['status']:<16} {r['n']:>6} {total:>12}")
    print()

def print_open(config: dict):
    conn, dest_db, tmp_db = open_db(config)
    rows = conn.execute(f"""
        SELECT id, vendor_name, invoice_number, amount_due, due_date, status, billed_to_llc
        FROM invoices
        WHERE status IN {sql_in(OPEN_STATUSES)}
        ORDER BY due_date ASC NULLS LAST
    """).fetchall()
    conn.close()

    print(f"\n{'ID':>4}  {'Vendor':<28} {'Inv #':<14} {'Amount':>10}  {'Due':>12}  {'LLC'}")
    print("-" * 90)
    for r in rows:
        amt = f"${r['amount_due']:,.2f}" if r["amount_due"] else "—"
        print(f"{r['id']:>4}  {str(r['vendor_name'] or '—'):<28} {str(r['invoice_number'] or '—'):<14} "
              f"{amt:>10}  {str(r['due_date'] or '—'):>12}  {r['billed_to_llc'] or '—'}")
    print()

def list_vendors(config: dict, store=None):
    root = config["paths"]["invoices_root"]
    try:
        if store:
            folders = sorted(f["name"] for f in store.list_folders(root) if f["name"].lower() != "inbox")
        else:
            folders = sorted(e.name for e in Path(root).iterdir() if e.is_dir() and e.name.lower() != "inbox")
        print(f"\nVendor folders under {root}:")
        for f in folders:
            print(f"  {f}")
        print(f"\nTotal: {len(folders)} folders\n")
    except Exception as exc:
        print(f"Error listing {root}: {exc}")

# ── Main pipeline ─────────────────────────────────────────────────────────────

def failed_step_names(step_results: dict) -> list:
    """Steps whose own except branch recorded a failure."""
    return [name for name, outcome in step_results.items()
            if str(outcome).startswith("FAILED:")]

def _exit_code(step_results: dict) -> int:
    """0 = every step that ran succeeded, 1 = at least one step raised.

    Each step is wrapped in its own try/except that records "FAILED: <exc>" and
    lets the pipeline continue, so the later steps still run. Until this existed
    the process exited 0 regardless: a Gmail auth failure reported success, the
    supervisor reviewed a report with data silently missing, and the Cloud Run
    execution counted as succeeded so max_retries could never retry it.

    Per-invoice errors never reach here — parse/file record those as
    status='error' rows — so one unreadable PDF does not fail the run.
    """
    return 1 if failed_step_names(step_results) else 0

def main():
    parser = argparse.ArgumentParser(description="AP Checker — Master Orchestrator")

    # Step flags
    parser.add_argument("--fetch-only",    action="store_true")
    parser.add_argument("--parse-only",    action="store_true")
    parser.add_argument("--queue-only",    action="store_true")
    parser.add_argument("--closeout-only", action="store_true")
    parser.add_argument("--audit-only",    action="store_true",
                        help="Run only step 5, the filing audit (proposals for a person)")

    # Utility
    parser.add_argument("--retry-errors",        action="store_true")
    parser.add_argument("--retry-missing-files", action="store_true",
                        help="Re-fetch Gmail attachments for invoices whose PDFs vanished from Drive")
    parser.add_argument("--reparse-invoice",     type=int, metavar="N")
    parser.add_argument("--status",              action="store_true")
    parser.add_argument("--open",                action="store_true")
    parser.add_argument("--list-vendors",        action="store_true")
    parser.add_argument("--no-summary",          action="store_true")
    parser.add_argument("--requeue-lost", action="store_true",
                        help="Before fetching, put back into the intake queue every message "
                             "the scan log says produced an invoice row that no longer exists "
                             "(removes the Completed label). Pair with --historical-paid-days.")
    parser.add_argument("--historical-paid-days", type=int, metavar="N",
                        help="Backfill rule: an invoice email older than N days at "
                             "intake is parsed, filed and marked PAID instead of "
                             "queued for approval. Never set on scheduled runs.")
    parser.add_argument("--dry-run",             action="store_true")
    parser.add_argument("--config",              default=ap_config_path())

    args = parser.parse_args()

    with open(args.config) as f:
        config = json.load(f)

    logger, log_file = setup_logging(config)

    # ── Initialize storage provider ───────────────────────────────────────────
    # NOTE: AP inbox (vendor PDFs) lives in Google Drive, NOT in GCS.
    #       The auto-factory would pick GCSFileStore (because GCS_BUCKET is set in Cloud Run),
    #       but the AP checker must read/write the Drive "Invoices" folder tree.
    if (os.getenv("K_SERVICE") or os.getenv("K_JOB") or os.getenv("CLOUD_RUN")
            or os.getenv("CLOUD_PLATFORM")):
        from core.providers.storage.gdrive import GDriveFileStore
        from core.config_loader import config_path as _cfg_path
        with open(_cfg_path("storage.json")) as _f:
            _storage_cfg = json.load(_f)
        _base_folder = _storage_cfg.get("gdrive_base_folder") or ""
        _base_folder_id = os.getenv("GDRIVE_BASE_FOLDER_ID") or _storage_cfg.get("gdrive_base_folder_id")
        _store = GDriveFileStore(base_folder_name=_base_folder, base_folder_id=_base_folder_id or None)
    else:
        _store = get_or_default_store()

    # ── Utility commands ──────────────────────────────────────────────────────
    if args.status:
        print_status(config)
        return 0
    if args.open:
        print_open(config)
        return 0
    if args.list_vendors:
        list_vendors(config, _store)
        return 0

    # ── Pipeline ──────────────────────────────────────────────────────────────
    # A re-parse is a SCOPED run, not a full one. `--reparse-invoice N` alone
    # used to leave run_all True, so it fetched mail, filed approved invoices
    # and sent the summary email on top of parsing the one row (F5). Counting it
    # here makes it behave like --parse-only for that id. Step 2 still runs —
    # its own guard is `run_all or args.parse_only or args.reparse_invoice`.
    only_flags = [args.fetch_only, args.parse_only, args.queue_only,
                  args.closeout_only, args.audit_only, bool(args.reparse_invoice)]
    run_all = not any(only_flags)

    step_results = {}

    logger.info("=" * 60)
    logger.info("AP Checker -- %s", datetime.now().strftime("%Y-%m-%d %H:%M"))
    logger.info("Mode: %s%s", config.get("mode", "production"), " [DRY RUN]" if args.dry_run else "")
    logger.info("=" * 60)

    # Direct imports (file rename eliminated the dynamic-loader hack)
    from step1_fetch import fetch_invoices, refetch_missing
    from step2_parse import parse_invoices
    from step3_queue import queue_approval
    from step4_file import check_closeout

    # Pre-step recovery: re-fetch Gmail attachments for invoices whose PDFs vanished from Drive
    if args.retry_missing_files:
        logger.info("-- Pre-step: Re-fetching missing PDFs from Gmail --")
        try:
            recovered = refetch_missing(config, dry_run=args.dry_run, store=_store)
            step_results["0 (Refetch)"] = f"{recovered} invoice PDF(s) recovered from Gmail"
        except Exception as exc:
            logger.error("refetch_missing failed: %s", exc, exc_info=True)
            step_results["0 (Refetch)"] = f"FAILED: {exc}"

    # Pre-step: re-queue messages whose saved rows were deleted (scan log ≠ table)
    if args.requeue_lost:
        logger.info("-- Pre-step: Re-queueing messages whose invoice rows were lost --")
        try:
            from step1_fetch import requeue_lost
            n = requeue_lost(config, dry_run=args.dry_run, store=_store)
            step_results["0 (Requeue)"] = f"{n} lost message(s) re-queued"
        except Exception as exc:
            logger.error("requeue_lost failed: %s", exc, exc_info=True)
            step_results["0 (Requeue)"] = f"FAILED: {exc}"

    # Step 1 - Fetch
    if run_all or args.fetch_only:
        logger.info("-- Step 1: Fetching invoice emails --")
        try:
            n = fetch_invoices(config, dry_run=args.dry_run, store=_store,
                               historical_days=args.historical_paid_days)
            step_results["1 (Fetch)"] = f"{n} new invoice(s) fetched"
        except Exception as exc:
            logger.error("Step 1 failed: %s", exc, exc_info=True)
            step_results["1 (Fetch)"] = f"FAILED: {exc}"

    # Step 2 - Parse (now also sets status='pending_approval' directly; step 3 is a no-op kept for back-compat)
    if run_all or args.parse_only or args.reparse_invoice:
        logger.info("-- Step 2: Parsing invoice PDFs with LLM --")
        try:
            n = parse_invoices(
                config,
                invoice_id=args.reparse_invoice,
                retry_errors=args.retry_errors,
                dry_run=args.dry_run,
                store=_store,
            )
            step_results["2 (Parse)"] = f"{n} invoice(s) parsed"
        except Exception as exc:
            logger.error("Step 2 failed: %s", exc, exc_info=True)
            step_results["2 (Parse)"] = f"FAILED: {exc}"

    # Step 3 - Queue for approval (DEPRECATED: now a no-op sweep; step 2 already advances status)
    if args.queue_only:
        logger.info("-- Step 3 [deprecated no-op]: Sweeping straggling 'parsed' rows --")
        try:
            n = queue_approval(config, dry_run=args.dry_run)
            step_results["3 (Queue)"] = f"{n} straggling invoice(s) swept"
        except Exception as exc:
            logger.error("Step 3 failed: %s", exc, exc_info=True)
            step_results["3 (Queue)"] = f"FAILED: {exc}"

    # Step 4 - Check closeout
    if run_all or args.closeout_only:
        logger.info("-- Step 4: Filing approved invoice PDFs --")
        try:
            n = check_closeout(config, dry_run=args.dry_run, store=_store)
            step_results["4 (Closeout)"] = f"{n} invoice(s) filed"
        except Exception as exc:
            logger.error("Step 4 failed: %s", exc, exc_info=True)
            step_results["4 (Closeout)"] = f"FAILED: {exc}"

    # Step 5 - Filing audit. The scheduled full run (Monday) is the weekly
    # audit; an on-demand pull (--no-summary, the GUI's Fetch from email) skips
    # it. It writes proposals only — a person approves each in AP Tools.
    if (run_all and not args.no_summary) or args.audit_only:
        logger.info("-- Step 5: Filing audit --")
        try:
            from step5_audit import run_audit
            summary = run_audit(config, store=_store, dry_run=args.dry_run)
            open_n = sum((summary.get("open") or {}).values())
            new_n = (summary.get("saved") or {}).get("new_open", 0)
            note = f"{new_n} new finding(s), {open_n} open — approve or reject in AP Tools → Filing Audit"
            if summary.get("model_unavailable"):
                note += f"; model unavailable for {summary['model_unavailable']} check(s)"
            step_results["5 (Audit)"] = note
        except Exception as exc:
            logger.error("Step 5 failed: %s", exc, exc_info=True)
            step_results["5 (Audit)"] = f"FAILED: {exc}"

    # Summary email (only on full run and if enabled)
    if run_all and not args.no_summary:
        if config.get("notifications", {}).get("send_daily_summary", True):
            send_summary_email(config, step_results, logger, log_file)

    logger.info("=" * 60)
    logger.info("Pipeline complete: %s", " | ".join(f"{k}: {v}" for k, v in step_results.items()))
    logger.info("=" * 60)

    rc = _exit_code(step_results)
    if rc:
        logger.error("Exit code %d — failed step(s): %s", rc,
                     ", ".join(sorted(failed_step_names(step_results))))
    return rc

from core.logging_config import configure_logging
from core.email_subject import internal_subject
configure_logging()

if __name__ == "__main__":
    # Change to project root so relative paths work
    os.chdir(PROJECT_ROOT)
    sys.exit(main())
