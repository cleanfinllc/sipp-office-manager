#!/usr/bin/env python3
"""
Monthly PPA Invoicing Pipeline Master Runner
=============================================
Runs Steps 1 -> 2 -> 3 -> 4 in sequence on the 2nd of each month,
then sends an HTML status report email to the configured notification address.

Stop-on-failure: if Steps 1-3 fail the remaining steps are skipped.
Step 4 (archive) failure is non-fatal -- drafts are still sent.
The status email is always sent, even when the pipeline aborts.

Usage:
    python scripts/run_pipeline.py                   # auto-detects previous month
    python scripts/run_pipeline.py --month 2026-03   # specific month
    python scripts/run_pipeline.py --skip-archive    # skip Step 4 (J: drive unavailable)

Logs are written to:
    logs/YYYY-MM_pipeline.log   (truncated at start of each run)
"""

import argparse
import json
import structlog
import re
import subprocess
import sys
from datetime import date, datetime
from dateutil.relativedelta import relativedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
import sys as _sys
if str(_REPO_ROOT) not in _sys.path:
    _sys.path.insert(0, str(_REPO_ROOT))

from core.providers.mail import get_mail_provider
from core.run_health import CONVENTION_NOTE

# -- Paths --------------------------------------------------------------------

SCRIPTS_DIR       = Path(__file__).parent
PROJECT_DIR       = SCRIPTS_DIR.parent

# -- Company config -----------------------------------------------------------
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import get_config
_company   = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))
NOTIFY_EMAIL = _company.get("notification_email", _company.get("admin_email", ""))

LOGS_DIR          = PROJECT_DIR / "logs"
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
EMAIL_CONFIG_JSON = module_config_path("ppa-invoicing", "llc-email-config.json")
CREDENTIALS_FILE  = Path(__file__).resolve().parents[3] / "credentials" / "credentials.json"  # canonical (2026-06-12)
CREDS_DIR    = Path(__file__).resolve().parent.parent.parent.parent / "credentials"

LOGS_DIR.mkdir(exist_ok=True)

# -- Args ---------------------------------------------------------------------

parser = argparse.ArgumentParser(description=f"{COMPANY_NAME} PPA invoicing pipeline master runner")
parser.add_argument(
    "--month", type=lambda s: datetime.strptime(s, "%Y-%m").date(),
    default=None, metavar="YYYY-MM",
    help="Target invoice month (default: previous calendar month)",
)
parser.add_argument(
    "--skip-archive", action="store_true",
    help="Skip Step 4 (archive to storage) -- useful when archive storage is not accessible",
)
parser.add_argument(
    "--dry-run", dest="dry_run", action="store_true",
    help="Preview only — no emails, no DB writes, no file changes",
)
parser.add_argument(
    "--no-email", dest="no_email", action="store_true",
    help="Skip the status report email",
)
args = parser.parse_args()

target_month = (
    args.month.replace(day=1) if args.month
    else date.today().replace(day=1) - relativedelta(months=1)
)
month_str   = target_month.strftime("%Y-%m")
month_label = target_month.strftime("%B %Y")

# -- Logging ------------------------------------------------------------------

log_file = LOGS_DIR / f"{month_str}_pipeline.log"

log = structlog.get_logger(__name__)

if args.dry_run:
    args.skip_archive = True
    # A dry run must not email anyone either: the status report went out
    # whatever the flag said, and step 2 still upserted site_uptime_daily.
    args.no_email = True
    log.info("[DRY RUN] Full pipeline — skipping drafts, DB writes, file saves, archiving.")

# -- Step runner --------------------------------------------------------------

DEGRADED_RC = 2   # a step that ran to the end but left an LLC undrafted


def run_step_rc(step_num: int, label: str, cmd: list[str]) -> int:
    """Run one pipeline step and return its exit code."""
    log.info(f"{'='*60}")
    log.info(f"STEP {step_num}: {label}")
    log.info(f"Command: {' '.join(cmd)}")
    log.info(f"{'='*60}")

    result = subprocess.run(cmd, cwd=str(PROJECT_DIR), text=True)

    if result.returncode == 0:
        log.info(f"Step {step_num} completed successfully")
    else:
        log.error(f"Step {step_num} failed (exit code {result.returncode})")
    return result.returncode


def run_step(step_num: int, label: str, cmd: list[str]) -> bool:
    """Run one pipeline step. Returns True on success, False on failure."""
    return run_step_rc(step_num, label, cmd) == 0

# -- Status email builder -----------------------------------------------------

_STEP_DESCRIPTIONS = {
    1: "Download Site Uptime Report from Gmail",
    2: "Process uptime data -- flag sites below 98% threshold",
    3: "Download invoice PDFs, analyse billing, create Gmail drafts",
    4: "Archive PDFs to LLC archive folders",
}

_STATUS_COLORS = {
    "ok":      "#22863a",   # green
    "fail":    "#cb2431",   # red
    "skip":    "#6a737d",   # grey
    "warning": "#e36209",   # amber
}

def _collect_pipeline_data() -> dict:
    """
    Collect supplementary data from files written by the pipeline steps:
    - Which LLCs had invoices downloaded (from invoice_downloads.json)
    - Billing flags found in the pipeline log
    - Per-LLC draft status (DRAFT / SENT / SKIPPED) parsed from log
    - Processed uptime file existence
    """
    data = {
        "llc_invoices"   : {},   # {project_co: [filenames]}
        "llc_draft_status": {},  # {project_co: "DRAFT" | "SENT" | "SKIPPED" | "NEW"}
        "billing_flags"  : [],   # list of flag strings extracted from log
        "uptime_ok"      : False,
        "archive_detail" : [],
        "llc_analysis"   : {},   # per-LLC invoice analysis from Script 3
    }

    # Invoice download map (written by Script 3)
    dl_map = PROJECT_DIR / "downloads" / f"{month_str}_invoice_downloads.json"
    if dl_map.exists():
        try:
            raw = json.loads(dl_map.read_text(encoding="utf-8"))
            data["llc_invoices"] = {
                llc: [Path(p).name for p in paths]
                for llc, paths in raw.items()
            }
        except Exception:
            pass

    # Per-LLC invoice analysis (written by Script 3)
    analysis_map = PROJECT_DIR / "downloads" / f"{month_str}_invoice_analysis.json"
    if analysis_map.exists():
        try:
            data["llc_analysis"] = json.loads(
                analysis_map.read_text(encoding="utf-8")
            )
        except Exception:
            pass
    if "llc_analysis" not in data:
        data["llc_analysis"] = {}

    # Per-LLC results (written by Script 3) — authoritative for draft status,
    # billing flags and completeness. The log parse below only ever worked
    # locally; the pipeline log is not written anywhere.
    data["incomplete"] = {}
    data["held"] = {}     # {project_co: reason} — send mode, kept as a draft
    res_map = PROJECT_DIR / "downloads" / f"{month_str}_invoice_results.json"
    if res_map.exists():
        try:
            for llc, r in json.loads(res_map.read_text(encoding="utf-8")).items():
                data["llc_draft_status"][llc] = r.get("status", "—")
                if r.get("held"):
                    data["held"][llc] = r["held"]
                for flag in r.get("billing_flags", []):
                    data["billing_flags"].append(f"{llc}: {flag}")
                if r.get("status") in ("MISSING", "NOT_DRAFTED"):
                    data["incomplete"][llc] = r.get("reason", r.get("status"))
                    data["llc_invoices"].setdefault(llc, [])
        except Exception:
            pass

    # Uptime billing issues (any day under 10%) from step 2's sidecar. None =
    # unknown, which the report must say rather than print a pass.
    from core.ppa_uptime_flags import read_uptime_billing_issues
    data["uptime_billing_issues"] = read_uptime_billing_issues(
        PROJECT_DIR / "processed", month_str)

    # Processed uptime report existence
    uptime_out = PROJECT_DIR / "processed" / f"{month_str}_uptime_processed.xlsx"
    data["uptime_ok"] = uptime_out.exists()

    # Parse pipeline log for billing flags and per-LLC draft status
    if log_file.exists():
        try:
            in_flags = False
            for line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
                # -- Billing flags --
                if "BILLING FLAGS" in line:
                    in_flags = True
                    continue
                if in_flags:
                    if "======" in line:
                        in_flags = False
                        continue
                    clean = line.split("] ", 1)[-1].strip()
                    if clean and not clean.startswith("BILLING"):
                        data["billing_flags"].append(clean)

                # -- Per-LLC draft status --
                # "  ✓ DRAFT → Entity 1 LLC"
                m = re.search(r"✓ DRAFT → (.+)$", line)
                if m:
                    data["llc_draft_status"][m.group(1).strip()] = "DRAFT"
                # "  ✓ SENT  → Entity 1 LLC"
                m = re.search(r"✓ SENT\s+→ (.+)$", line)
                if m:
                    data["llc_draft_status"][m.group(1).strip()] = "SENT"
                # "  ─ DRAFT EXISTS (DB) → Entity 1 LLC — skipped"
                # "  ─ DRAFT EXISTS (Gmail) → Entity 1 LLC"
                m = re.search(r"─ (?:DRAFT|SENT) EXISTS.*?→ (.+?)(?:\s*—|\s*$)", line)
                if m:
                    llc = m.group(1).strip()
                    if llc not in data["llc_draft_status"]:
                        status = "SENT" if "SENT EXISTS" in line else "SKIPPED"
                        data["llc_draft_status"][llc] = status
        except Exception:
            pass

    return data

def _read_log() -> str:
    """Return the pipeline log content, or a placeholder if unavailable."""
    try:
        return log_file.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return "(log unavailable)"

def _build_status_html(step_results: dict, start_time: datetime,
                       pipeline_ok: bool, pipeline_data: dict) -> str:
    """Build a rich HTML status report email body."""
    elapsed     = datetime.now() - start_time
    mins, secs  = divmod(int(elapsed.total_seconds()), 60)
    run_ts      = start_time.strftime("%Y-%m-%d %H:%M:%S")
    mode_label  = "Saved as DRAFTS (review before sending)"
    overall_col = _STATUS_COLORS["ok"] if pipeline_ok else _STATUS_COLORS["fail"]
    overall_txt = "PIPELINE COMPLETE" if pipeline_ok else "PIPELINE ABORTED"

    # -- Step rows ------------------------------------------------------------
    step_rows = ""
    for num in sorted(_STEP_DESCRIPTIONS):
        result  = step_results.get(num, {})
        skipped = result.get("skipped", False)
        ok      = result.get("ok", False)
        ran     = result.get("ran", False)

        if skipped:
            icon  = ">>"
            color = _STATUS_COLORS["skip"]
            badge = "SKIPPED"
        elif not ran:
            icon  = "--"
            color = _STATUS_COLORS["skip"]
            badge = "NOT RUN"
        elif ok:
            icon  = "OK"
            color = _STATUS_COLORS["ok"]
            badge = "PASSED"
        else:
            icon  = "X"
            color = _STATUS_COLORS["fail"]
            badge = "FAILED"

        step_rows += f"""
        <tr>
          <td style="padding:8px 12px;border-bottom:1px solid #e1e4e8;color:#586069;">
            Step {num}</td>
          <td style="padding:8px 12px;border-bottom:1px solid #e1e4e8;">
            {_STEP_DESCRIPTIONS[num]}</td>
          <td style="padding:8px 12px;border-bottom:1px solid #e1e4e8;font-weight:bold;
              color:{color};">{icon} {badge}</td>
        </tr>"""

    # -- Invoice rows (with draft status) -------------------------------------
    llc_invoices     = pipeline_data.get("llc_invoices", {})
    llc_draft_status = pipeline_data.get("llc_draft_status", {})

    _DRAFT_STATUS_STYLE = {
        "DRAFT":  ("color:#0366d6;font-weight:bold;", "DRAFT"),
        "SENT":   ("color:#22863a;font-weight:bold;", "SENT"),
        "SENT_NOW": ("color:#22863a;font-weight:bold;", "SENT (this run)"),
        "SKIPPED":("color:#6a737d;",                   "SKIP (exists)"),
        "MISSING":("color:#cb2431;font-weight:bold;", "MISSING"),
        "NOT_DRAFTED": ("color:#cb2431;font-weight:bold;", "NOT DRAFTED"),
    }

    llc_analysis  = pipeline_data.get("llc_analysis", {})

    invoice_rows = ""
    if llc_invoices:
        for llc, files in sorted(llc_invoices.items()):
            filenames = "<br>".join(f"&nbsp;&nbsp; {f}" for f in files)
            ds = llc_draft_status.get(llc, "—")
            ds_style, ds_label = _DRAFT_STATUS_STYLE.get(ds, ("color:#586069;", ds))

            an = llc_analysis.get(llc, {})
            total_due    = an.get("total_due")
            total_kwh    = an.get("total_kwh")
            has_issues   = not an.get("ok", True) and an.get("issues")
            row_bg       = "background:#fff8e1;" if has_issues else ""

            amount_str = f"${total_due:>10,.2f}" if total_due is not None else "—"
            kwh_str    = f"{total_kwh:>12,.1f}"  if total_kwh is not None else "—"

            # Inline issue badge (MATH_MISMATCH, WRONG_PERIOD, etc.)
            issue_badge = ""
            if has_issues:
                codes = ", ".join(an.get("issues", []))
                issue_badge = (
                    f'<br><span style="font-size:11px;color:#cb2431;'
                    f'font-weight:bold;">⚠ {codes}</span>'
                )

            invoice_rows += f"""
        <tr style="{row_bg}">
          <td style="padding:6px 12px;border-bottom:1px solid #e1e4e8;">
            {llc}{issue_badge}</td>
          <td style="padding:6px 12px;border-bottom:1px solid #e1e4e8;
              text-align:right;font-family:monospace;">{amount_str}</td>
          <td style="padding:6px 12px;border-bottom:1px solid #e1e4e8;
              text-align:right;font-family:monospace;">{kwh_str}</td>
          <td style="padding:6px 12px;border-bottom:1px solid #e1e4e8;
              font-size:12px;color:#586069;">{filenames}</td>
          <td style="padding:6px 12px;border-bottom:1px solid #e1e4e8;
              {ds_style}">{ds_label}</td>
        </tr>"""
    else:
        invoice_rows = """
        <tr><td colspan="5" style="padding:8px 12px;color:#cb2431;">
          No invoices downloaded -- check Step 3 log.</td></tr>"""

    # -- Billing flags section ------------------------------------------------
    flags = pipeline_data.get("billing_flags", [])
    if flags:
        flag_lines = "".join(
            f'<li style="margin:4px 0;">{f}</li>' for f in flags
        )
        billing_section = f"""
      <h3 style="color:{_STATUS_COLORS['warning']};margin:24px 0 8px;">
        Billing Flags -- Review Before Sending</h3>
      <div style="background:#fff8e1;border-left:4px solid {_STATUS_COLORS['warning']};
          padding:12px 16px;border-radius:4px;">
        <ul style="margin:0;padding-left:20px;font-size:14px;">{flag_lines}</ul>
      </div>"""
    else:
        billing_section = f"""
      <h3 style="color:{_STATUS_COLORS['ok']};margin:24px 0 8px;">
        Invoice PDF Checks Passed</h3>
      <p style="color:#586069;font-size:14px;margin:0;">
        All invoice PDFs passed rate x kWh, total, and period checks.</p>"""
    # The PDF checks say nothing about a site that was down: that is the uptime
    # flag, and it leads this block.
    from core.ppa_uptime_flags import html_section as _uptime_html
    billing_section = _uptime_html(
        pipeline_data.get("uptime_billing_issues"), _STATUS_COLORS) + billing_section

    # -- Drafts created / skipped sections -----------------------------------
    llc_draft_status = pipeline_data.get("llc_draft_status", {})
    drafts_created = [llc for llc, s in sorted(llc_draft_status.items()) if s == "DRAFT"]
    drafts_skipped = [llc for llc, s in sorted(llc_draft_status.items()) if s == "SKIPPED"]
    sent_now = [llc for llc, s in sorted(llc_draft_status.items()) if s == "SENT_NOW"]
    held = pipeline_data.get("held") or {}

    def _draft_rows(items, label_style):
        return "".join(
            f'<tr><td style="padding:4px 12px;font-size:13px;{label_style}">'
            f'{llc}</td></tr>'
            for llc in items
        )

    if drafts_created:
        created_rows = _draft_rows(drafts_created, "color:#0366d6;font-weight:bold;")
        drafts_created_section = f"""
      <h3 style="margin:24px 0 8px;color:#24292e;">
        Drafts Created ({len(drafts_created)})</h3>
      <table style="width:100%;border-collapse:collapse;border:1px solid #e1e4e8;
          border-radius:6px;font-size:14px;">
        <tbody>{created_rows}</tbody>
      </table>"""
    else:
        drafts_created_section = ""

    if sent_now:
        drafts_created_section = f"""
      <h3 style="margin:24px 0 8px;color:#22863a;">
        Invoices Sent Automatically ({len(sent_now)})</h3>
      <table style="width:100%;border-collapse:collapse;border:1px solid #e1e4e8;
          border-radius:6px;font-size:14px;">
        <tbody>{_draft_rows(sent_now, "color:#22863a;font-weight:bold;")}</tbody>
      </table>""" + drafts_created_section
    if held:
        held_rows = "".join(
            f'<tr><td style="padding:4px 12px;font-size:13px;color:#b08800;'
            f'font-weight:bold;">{llc}</td><td style="padding:4px 12px;'
            f'font-size:13px;color:#586069;">{why}</td></tr>'
            for llc, why in sorted(held.items()))
        drafts_created_section = f"""
      <h3 style="margin:24px 0 8px;color:#b08800;">
        Held for Review ({len(held)}) — NOT sent; the draft is in Gmail</h3>
      <table style="width:100%;border-collapse:collapse;border:1px solid #f9c513;
          border-radius:6px;font-size:14px;">
        <tbody>{held_rows}</tbody>
      </table>""" + drafts_created_section

    if drafts_skipped:
        skipped_rows = _draft_rows(drafts_skipped, "color:#6a737d;")
        drafts_skipped_section = f"""
      <h3 style="margin:24px 0 8px;color:#6a737d;">
        Drafts Skipped — already existed ({len(drafts_skipped)})</h3>
      <table style="width:100%;border-collapse:collapse;border:1px solid #e1e4e8;
          border-radius:6px;font-size:14px;">
        <tbody>{skipped_rows}</tbody>
      </table>"""
    else:
        drafts_skipped_section = ""

    incomplete = pipeline_data.get("incomplete") or {}
    if incomplete:
        nd_rows = "".join(
            f'<tr><td style="padding:4px 12px;font-size:13px;color:#cb2431;'
            f'font-weight:bold;">{llc}</td><td style="padding:4px 12px;'
            f'font-size:13px;color:#586069;">{why}</td></tr>'
            for llc, why in sorted(incomplete.items()))
        drafts_skipped_section += f"""
      <h3 style="margin:24px 0 8px;color:#cb2431;">
        Not Drafted ({len(incomplete)}) — invoice missing or for the wrong month</h3>
      <table style="width:100%;border-collapse:collapse;border:1px solid #ffdce0;
          border-radius:6px;font-size:14px;">
        <tbody>{nd_rows}</tbody>
      </table>
      <p style="font-size:13px;color:#586069;">Check the invoicing mailbox (including
        spam) for these LLCs' source invoices, then re-run the PPA agent.</p>"""

    # -- Action required block ------------------------------------------------
    waiting = len(drafts_created) + len(drafts_skipped)
    if pipeline_ok and not waiting:
        action_block = f"""
      <div style="background:#f0fff4;border:1px solid #34d058;border-radius:6px;
          padding:16px;margin:24px 0;">
        <strong style="color:#22863a;">No Action Required</strong>
        <p style="margin:8px 0 0;font-size:14px;">
          {len(sent_now)} invoice(s) were sent automatically. Nothing is waiting in Drafts.
        </p>
      </div>"""
    elif pipeline_ok:
        action_block = f"""
      <div style="background:#f1f8ff;border:1px solid #c8e1ff;border-radius:6px;
          padding:16px;margin:24px 0;">
        <strong style="color:#0366d6;">Action Required</strong>
        <p style="margin:8px 0 0;font-size:14px;">
          {len(drafts_created) + len(drafts_skipped)} invoice draft(s) are waiting in Gmail.<br>
          Review and send at
          <a href="https://mail.google.com" style="color:#0366d6;">
            {NOTIFY_EMAIL}</a>.
        </p>
      </div>"""
    else:
        action_block = f"""
      <div style="background:#ffeef0;border:1px solid #ffdce0;border-radius:6px;
          padding:16px;margin:24px 0;">
        <strong style="color:{_STATUS_COLORS['fail']};">Pipeline Aborted</strong>
        <p style="margin:8px 0 0;font-size:14px;">
          One or more steps failed. Check the pipeline log for details and re-run.<br>
          Log: <code>{log_file}</code>
        </p>
      </div>"""

    # -- Full HTML ------------------------------------------------------------
    return f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
    background:#f6f8fa;margin:0;padding:24px;">

  <div style="max-width:680px;margin:0 auto;background:#fff;border-radius:8px;
      border:1px solid #e1e4e8;overflow:hidden;">

    <!-- Header -->
    <div style="background:#24292e;padding:20px 24px;">
      <div style="color:#fff;font-size:20px;font-weight:600;">
        {COMPANY_NAME} -- PPA Invoicing Pipeline</div>
      <div style="color:#8b949e;font-size:13px;margin-top:4px;">
        {month_label} &nbsp;&middot;&nbsp; Run at {run_ts}</div>
    </div>

    <!-- Status banner -->
    <div style="background:{overall_col};padding:14px 24px;">
      <span style="color:#fff;font-size:16px;font-weight:600;">{overall_txt}</span>
      <span style="color:rgba(255,255,255,0.8);font-size:13px;margin-left:16px;">
        Elapsed: {mins}m {secs}s &nbsp;&middot;&nbsp; Mode: {mode_label}</span>
    </div>

    <div style="padding:24px;">

      <!-- Steps table -->
      <h3 style="margin:0 0 12px;color:#24292e;">Pipeline Steps</h3>
      <table style="width:100%;border-collapse:collapse;border:1px solid #e1e4e8;
          border-radius:6px;font-size:14px;">
        <thead>
          <tr style="background:#f6f8fa;">
            <th style="padding:8px 12px;text-align:left;border-bottom:1px solid #e1e4e8;
                color:#586069;font-weight:600;width:80px;">Step</th>
            <th style="padding:8px 12px;text-align:left;border-bottom:1px solid #e1e4e8;
                color:#586069;font-weight:600;">Description</th>
            <th style="padding:8px 12px;text-align:left;border-bottom:1px solid #e1e4e8;
                color:#586069;font-weight:600;width:110px;">Result</th>
          </tr>
        </thead>
        <tbody>{step_rows}
        </tbody>
      </table>

      {billing_section}

      <!-- Invoices table -->
      <h3 style="margin:24px 0 12px;color:#24292e;">
        Invoices Downloaded ({len(llc_invoices)}/8)</h3>
      <table style="width:100%;border-collapse:collapse;border:1px solid #e1e4e8;
          border-radius:6px;font-size:14px;">
        <thead>
          <tr style="background:#f6f8fa;">
            <th style="padding:8px 12px;text-align:left;border-bottom:1px solid #e1e4e8;
                color:#586069;font-weight:600;">LLC</th>
            <th style="padding:8px 12px;text-align:right;border-bottom:1px solid #e1e4e8;
                color:#586069;font-weight:600;">Amount</th>
            <th style="padding:8px 12px;text-align:right;border-bottom:1px solid #e1e4e8;
                color:#586069;font-weight:600;">kWh</th>
            <th style="padding:8px 12px;text-align:left;border-bottom:1px solid #e1e4e8;
                color:#586069;font-weight:600;">File</th>
            <th style="padding:8px 12px;text-align:left;border-bottom:1px solid #e1e4e8;
                color:#586069;font-weight:600;width:120px;">Status</th>
          </tr>
        </thead>
        <tbody>{invoice_rows}
        </tbody>
      </table>

      {drafts_created_section}

      {drafts_skipped_section}

      {action_block}

      <!-- Run log -->
      <h3 style="margin:24px 0 8px;color:#24292e;">Run Log</h3>
      <pre style="background:#f6f8fa;border:1px solid #e1e4e8;border-radius:6px;
          padding:12px 16px;font-size:11px;font-family:monospace;white-space:pre-wrap;
          max-height:500px;overflow-y:auto;color:#24292e;">{_read_log()}</pre>

    </div><!-- /padding -->

    <!-- Footer -->
    <div style="background:#f6f8fa;border-top:1px solid #e1e4e8;padding:12px 24px;">
      <span style="color:#586069;font-size:12px;">
        Automated by {COMPANY_NAME} PPA Pipeline &nbsp;&middot;&nbsp;
        Log: <code style="font-size:11px;">{log_file.name}</code>
      </span>
    </div>

  </div>
</body></html>"""

def _send_status_email(step_results: dict, start_time: datetime,
                       pipeline_ok: bool) -> None:
    """Send the HTML status report to the notification address."""
    try:
        client = get_mail_provider(purpose="invoicing")
    except Exception as e:
        log.warning(f"Status email skipped -- email auth failed: {e}")
        return

    try:
        email_cfg     = json.loads(EMAIL_CONFIG_JSON.read_text(encoding="utf-8"))
        notify_to     = email_cfg.get("notification_email", email_cfg.get("from_email", ""))
        from_email    = email_cfg.get("from_email", "")
    except Exception as e:
        log.warning(f"Status email: could not read llc-email-config.json: {e}")
        return

    if not notify_to:
        log.warning("Status email: notification_email not set in llc-email-config.json")
        return

    pipeline_data = _collect_pipeline_data()
    html_body     = _build_status_html(step_results, start_time, pipeline_ok, pipeline_data)

    incomplete  = pipeline_data.get("incomplete") or {}
    if not pipeline_ok:
        status_word = "FAILED"
    elif incomplete:
        # Every step can succeed while an LLC goes undrafted (source invoice
        # missing or for the wrong period). The 2026-10-02 12:14 report drafted
        # 4 of 8 and still said "Complete".
        status_word = f"INCOMPLETE — {len(incomplete)} LLC(s) not drafted"
    else:
        status_word = "Complete"
    held = pipeline_data.get("held") or {}
    if pipeline_ok and held:
        status_word += f" — {len(held)} HELD FOR REVIEW"
    if pipeline_ok:
        from core.ppa_uptime_flags import subject_tag as _uptime_tag
        status_word += _uptime_tag(pipeline_data.get("uptime_billing_issues"))
    subject     = internal_subject(f"PPA Invoicing — {month_label} — {status_word}")

    msg             = MIMEMultipart("alternative")
    msg["From"]     = from_email
    msg["To"]       = notify_to
    msg["Subject"]  = subject
    msg.attach(MIMEText(html_body, "html"))

    try:
        # backlog W9.3: the HTML body was previously sent as plain text because
        # send_message had no html_body param — the status report went out
        # degraded since W3.5. Pass it as html_body so the message is
        # multipart/alternative and arrives as HTML.
        client.send_message(
            to=notify_to, subject=subject,
            body="PPA invoicing pipeline status — see HTML.",
            html_body=html_body,
        )
        log.info(f"Status report sent -> {notify_to}")
    except Exception as e:
        log.warning(f"Status email send failed (non-fatal): {e}")

# -- Main ---------------------------------------------------------------------

def main():
    start_time   = datetime.now()
    step_results = {}   # {step_num: {"ran": bool, "ok": bool, "skipped": bool}}
    exit_code    = 0

    log.info("")
    log.info("=" * 60)
    log.info(f"  {COMPANY_NAME} -- Monthly PPA Invoicing Pipeline")
    log.info(f"  Month  : {month_label}")
    log.info(f"  Started: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    log.info("  Mode   : Save as DRAFTS (review before sending)")
    log.info(f"  Archive: {'SKIP (--skip-archive)' if args.skip_archive else 'Copy to archive folders (Step 4)'}")
    log.info("=" * 60)
    log.info("")

    py = sys.executable

    # -- Step 1: Download Site Uptime Report -----------------------------------
    step_results[1] = {"ran": True, "skipped": False}
    ok = run_step(1, "1-download-uptime-report.py", [
        py, str(SCRIPTS_DIR / "1-download-uptime-report.py"),
        "--month", month_str,
    ])
    step_results[1]["ok"] = ok
    if not ok:
        log.error("Pipeline aborted at Step 1.")
        step_results.update({2: {"ran": False, "ok": False, "skipped": False},
                             3: {"ran": False, "ok": False, "skipped": False},
                             4: {"ran": False, "ok": False, "skipped": False}})
        _print_summary(step_results, start_time, aborted=True)
        _send_status_email(step_results, start_time, pipeline_ok=False)
        sys.exit(1)

    # -- Step 2: Process Uptime Report -----------------------------------------
    uptime_xlsx = PROJECT_DIR / "downloads" / f"{month_str}_site_uptime_report.xlsx"
    step_results[2] = {"ran": True, "skipped": False}
    ok = run_step(2, "2-process-uptime-report.py", [
        py, str(SCRIPTS_DIR / "2-process-uptime-report.py"),
        "--input", str(uptime_xlsx),
    ] + (["--no-db"] if args.dry_run else []))
    step_results[2]["ok"] = ok
    if not ok:
        log.error("Pipeline aborted at Step 2.")
        step_results.update({3: {"ran": False, "ok": False, "skipped": False},
                             4: {"ran": False, "ok": False, "skipped": False}})
        _print_summary(step_results, start_time, aborted=True)
        _send_status_email(step_results, start_time, pipeline_ok=False)
        sys.exit(2)

    # -- Step 3: Download invoices, analyse PDFs, draft/send emails ------------
    step3_cmd = [
        py, str(SCRIPTS_DIR / "3-download-and-send-invoices.py"),
        "--month", month_str,
    ]
    if args.dry_run:
        step3_cmd.append("--dry-run")
    step_results[3] = {"ran": True, "skipped": False}
    rc3 = run_step_rc(3, "3-download-and-send-invoices.py", step3_cmd)
    # rc 2 = step 3 ran to the end but one or more LLCs were NOT drafted
    # (missing / wrong-period / no recipients). The other LLCs' drafts exist and
    # must still be archived, so continue -- and exit 2 at the end so the run is
    # never graded a success.
    step3_degraded = rc3 == DEGRADED_RC
    ok = rc3 in (0, DEGRADED_RC)
    step_results[3]["ok"] = ok
    step_results[3]["degraded"] = step3_degraded
    if not ok:
        log.error("Pipeline aborted at Step 3.")
        step_results[4] = {"ran": False, "ok": False, "skipped": False}
        _print_summary(step_results, start_time, aborted=True)
        _send_status_email(step_results, start_time, pipeline_ok=False)
        sys.exit(3)

    # -- Step 4: Archive PDFs to J: drive --------------------------------------
    if args.skip_archive:
        log.info(f"{'='*60}")
        log.info("STEP 4: Skipped (--skip-archive flag set)")
        log.info(f"{'='*60}")
        step_results[4] = {"ran": False, "ok": False, "skipped": True}
    else:
        step_results[4] = {"ran": True, "skipped": False}
        ok = run_step(4, "4-archive-invoices.py", [
            py, str(SCRIPTS_DIR / "4-archive-invoices.py"),
            "--month", month_str,
        ])
        step_results[4]["ok"] = ok
        if not ok:
            log.warning(
                "Step 4 (archive) failed -- invoices were drafted successfully.\n"
                f"Re-run once archive storage is accessible:\n"
                f"  python scripts\\4_archive_invoices.py --month {month_str}"
            )
            exit_code = 4  # non-fatal: pipeline is otherwise complete

    # -- Summary + status email ------------------------------------------------
    pipeline_ok = exit_code == 0  # archive warning is not a pipeline failure
    if exit_code == 0 and step3_degraded:
        exit_code = DEGRADED_RC
        log.warning("Step 3 left one or more LLCs undrafted -- exiting 2 (DEGRADED).")
        print(CONVENTION_NOTE)
    _print_summary(step_results, start_time, aborted=False)

    if not args.no_email:
        log.info("Sending pipeline status report email...")
        _send_status_email(step_results, start_time, pipeline_ok=pipeline_ok)
    else:
        log.info("--no-email: skipping status report email.")

    sys.exit(exit_code)

# -- Console summary ----------------------------------------------------------

def _print_summary(step_results: dict, start_time: datetime, aborted: bool) -> None:
    elapsed    = datetime.now() - start_time
    mins, secs = divmod(int(elapsed.total_seconds()), 60)
    passed     = sum(1 for r in step_results.values() if r.get("ok"))
    total      = sum(1 for r in step_results.values() if r.get("ran"))
    status     = "ABORTED" if aborted else "COMPLETE"

    log.info("")
    log.info("=" * 60)
    log.info(f"  Pipeline {status}")
    log.info(f"  Steps passed : {passed}/{total}")
    log.info(f"  Elapsed      : {mins}m {secs}s")
    if not aborted:
        log.info("  Next: if draft created, then review Gmail drafts, and send.")
        log.info(f"  Status report sent to {NOTIFY_EMAIL}")
    log.info("=" * 60)
    log.info(f"Full log: {log_file}")

from core.logging_config import configure_logging
from core.email_subject import internal_subject
configure_logging()

if __name__ == "__main__":
    main()