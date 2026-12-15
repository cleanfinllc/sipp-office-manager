"""
run_weekly_report.py -- Weekly O&M report orchestrator.

Runs every Monday at 8:00 AM via Windows Task Scheduler.
Pipeline order:
  Step 0   -- fetch_qbo_costs.py   : Pull PM + Insurance costs from QuickBooks
  Step 0a  -- fetch_new_invoices.py: Scan Invoices for new PDFs via GDrive API (LLM + QBO cross-ref)
  Step 1   -- 5_report.py          : Build Excel workbook and email it

Usage:
  python scripts\\run_weekly_report.py                    # generate + email (draft in test mode)
  python scripts\\run_weekly_report.py --dry-run          # build Excel only, no email
  python scripts\\run_weekly_report.py --send             # force-send email
  python scripts\\run_weekly_report.py --skip-qbo         # skip QBO fetch (use cached DB data)
  python scripts\\run_weekly_report.py --skip-invoice-scan # skip invoice PDF scan
"""

import sys
import os
import json
import subprocess
import argparse
import logging
from datetime import datetime

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, REPO_ROOT)

from core.config_loader import module_config_path

def setup_logging(config):
    logs_dir = os.path.join(PROJECT_ROOT, config["paths"].get("logs_dir", "logs"))
    os.makedirs(logs_dir, exist_ok=True)
    log_path = os.path.join(logs_dir, f"{datetime.now().strftime('%Y-%m-%d')}_weekly_report.log")
    return log_path

def run_step(label, cmd, warn_on_fail=False, env=None):
    """Run a subprocess step. Returns its exit code (0 = succeeded)."""
    logging.info(f"--- {label}")
    result = subprocess.run(cmd, capture_output=False, env=env)
    if result.returncode == 0:
        logging.info(f"    [OK]  {label}")
    else:
        msg = f"    [!]  {label} failed (exit code {result.returncode})"
        if warn_on_fail:
            logging.warning(msg + " -- continuing")
        else:
            logging.error(msg)
    return result.returncode


# Step keys, in pipeline order. A step that did not run (skipped by flag) is
# simply absent from the results dict.
STEP_QBO, STEP_SCAN, STEP_REPORT = "qbo", "invoice_scan", "report"

STALE_BANNERS = {
    STEP_QBO: "QBO costs STALE: the QuickBooks cost fetch failed (exit {rc}); "
              "PM, insurance and accounting figures may be out of date.",
    STEP_SCAN: "Invoice scan INCOMPLETE: the invoice PDF scan failed (exit {rc}); "
               "recent vendor invoices may be missing.",
}


def _exit_code(results):
    """Exit code for the whole run from per-step return codes.

    1  the report itself was not built (crash)
    2  the report was built but an upstream step failed, so it is stale or
       incomplete (D1 'degraded')
    0  every step that ran succeeded

    The QBO step's return code used to be thrown away: ``qbo-creds.json not
    found`` produced rc=0 on every weekly run for two months.
    """
    if results.get(STEP_REPORT) != 0:
        return 1
    if any(rc != 0 for step, rc in results.items() if step != STEP_REPORT):
        return 2
    return 0


def _banners(results):
    return [text.format(rc=results[step]) for step, text in STALE_BANNERS.items()
            if results.get(step) not in (None, 0)]

def main():
    parser = argparse.ArgumentParser(description="Weekly O&M report orchestrator.")
    parser.add_argument("--dry-run",           action="store_true",
                        help="Build Excel only -- no email")
    parser.add_argument("--send",              action="store_true",
                        help="Force-send email (even in test mode)")
    parser.add_argument("--output",            default=None,
                        help="Custom output path for Excel file")
    parser.add_argument("--skip-qbo",          action="store_true",
                        help="Skip QBO cost fetch (use cached DB data)")
    parser.add_argument("--skip-invoice-scan", action="store_true",
                        help="Skip invoice PDF scan -- use if GDrive not accessible")
    parser.add_argument("--no-email",           action="store_true",
                        help="Skip email step")
    args = parser.parse_args()

    config_path = module_config_path("om-manager", "om-config.json")
    with open(config_path) as f:
        config = json.load(f)

    log_path = setup_logging(config)
    mode     = config.get("mode", "test")

    logging.info("=" * 60)
    logging.info(f"O&M Manager -- Weekly Report  [mode={mode.upper()}]")
    logging.info(f"Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logging.info("=" * 60)

    # ------------------------------------------------------------------
    # Step 0: Refresh QBO costs (PM + Insurance)
    # ------------------------------------------------------------------
    results = {}
    if not args.skip_qbo:
        qbo_cmd = [sys.executable, os.path.join(SCRIPT_DIR, "fetch-qbo-costs.py")]
        if args.dry_run:
            qbo_cmd.append("--dry-run")   # a dry run must not upsert QBO rows
        results[STEP_QBO] = run_step(
            "Fetching QBO costs (Preventive Maintenance + Insurance)",
            qbo_cmd,
            warn_on_fail=False,  # the report is still built, but flagged stale
        )
    else:
        logging.info("--- Skipping QBO cost fetch (--skip-qbo)")

    # ------------------------------------------------------------------
    # Step 0a: Scan Invoices for new 2026+ PDFs via GDrive API
    # Runs AFTER QBO so cross-reference against QBO records works.
    # Non-fatal: if GDrive is not accessible we log a warning and continue.
    # ------------------------------------------------------------------
    if not args.skip_invoice_scan:
        # The invoice scan uses the default Drive credential chain (service
        # account via domain-wide delegation). The old dedicated
        # credentials/gdrive-token.json is retired — Drive access now goes
        # through the SA key (gmail-sa-key) or the Cloud Run attached SA.
        scan_env = os.environ.copy()
        scan_cmd = [sys.executable, os.path.join(SCRIPT_DIR, "fetch-new-invoices.py")]
        if args.dry_run:
            scan_cmd.append("--dry-run")
        results[STEP_SCAN] = run_step(
            "Scanning Invoices for new invoices via GDrive API (LLM + QBO cross-ref)",
            scan_cmd,
            warn_on_fail=True,   # non-fatal: GDrive may not be accessible
            env=scan_env,
        )
    else:
        logging.info("--- Skipping invoice scan (--skip-invoice-scan)")

    # ------------------------------------------------------------------
    # Step 1: Build Excel report + email
    # ------------------------------------------------------------------
    report_cmd = [sys.executable, os.path.join(SCRIPT_DIR, "5-report.py")]
    if args.dry_run:
        report_cmd.append("--dry-run")
    if args.send:
        report_cmd.append("--send")
    if args.no_email:
        report_cmd.append("--no-email")
    if args.output:
        report_cmd += ["--output", args.output]
    for banner in _banners(results):
        report_cmd += ["--banner", banner]

    results[STEP_REPORT] = run_step("Building Excel report and emailing", report_cmd,
                                    warn_on_fail=False)
    code = _exit_code(results)

    if code == 0:
        logging.info("[OK]  Weekly report complete.")
    elif code == 2:
        logging.warning("[!]  Weekly report built but DEGRADED (an upstream step failed).")
    else:
        logging.error("[X]  Report step failed. Check output above for details.")

    # stdout is all the reviewing LLM sees: say why the code is what it is.
    from core.run_health import RunHealth
    health = RunHealth("om-weekly")
    for step, rc in results.items():
        if rc != 0:
            (health.fail if step == STEP_REPORT else health.degraded)(f"step '{step}' exited {rc}")
    health.print_summary()

    logging.info(f"Log: {log_path}")
    sys.exit(code)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
