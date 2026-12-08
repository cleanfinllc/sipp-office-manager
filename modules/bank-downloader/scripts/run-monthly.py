"""
Monthly Statement Workflow
=========================================
Single entry point that runs both pipeline steps in sequence:

  Step 1  download_statements.py  -- download PDFs from all banks to staging
  Step 2  rename_statements.py    -- rename and file PDFs to Google Drive 

After both steps complete, emails a summary to the configured notification address.

Usage
-----
  # Full run for previous month (default)
  python scripts\run_monthly.py

  # Specific month
  python scripts\run_monthly.py --start-date 04-2026

  # Date range (bulk backfill)
  python scripts\run_monthly.py --start-date 01-2026 --end-date 04-2026

  # One bank only
  python scripts\run_monthly.py --bank bank_1

  # Preview: no files downloaded or moved
  python scripts\run_monthly.py --dry-run

  # Only download (skip rename/file step)
  python scripts\run_monthly.py --download-only

  # Only rename/file what's already in staging
  python scripts\run_monthly.py --rename-only

  # Skip the summary email
  python scripts\run_monthly.py --no-email

  # Override staging folder
  python scripts\run_monthly.py --staging C:\\path\\to\\folder
"""

import argparse
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import structlog

# -- Force UTF-8 output so Unicode chars print correctly on Windows ------------
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# -- Resolve script paths relative to this file --------------------------------
HERE     = Path(__file__).resolve().parent
DOWNLOAD = HERE / "download-statements.py"
RENAME   = HERE / "rename-statements.py"
LOG_DIR  = HERE.parent / "logs"

# -- Company config -----------------------------------------------------------
ROOT_DIR = str(Path(__file__).resolve().parent.parent.parent.parent)
sys.path.insert(0, ROOT_DIR)
from core.config_loader import get_config
_company     = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))
from core.mail_recipients import internal_report_to
REPORT_TO    = internal_report_to(_company)

# No credential constants here: mail auth belongs to
# get_mail_provider(purpose="om"). What this replaced was already dead — and
# pointed at token-cash.json, a copy-paste from Cash Management that no longer
# matched the purpose this agent actually mails as (W9.4).

def setup_logging(period: str) -> tuple:
    """Set up file + console logging. Returns (logger, log_file_path).

    structlog, not stdlib logging: this returned ``logging.get_logger(...)``,
    which does not exist (stdlib spells it ``getLogger``). Every run died with
    AttributeError on the first line of main(), so the dashboard Launch button
    never got past this call.
    """
    LOG_DIR.mkdir(exist_ok=True)
    safe = period.replace(" -> ", "_to_")
    log_file = LOG_DIR / f"{datetime.now().strftime('%Y%m%d')}_{safe}_bank_downloader.log"
    return structlog.get_logger("bank_downloader"), str(log_file)

def prev_month_str() -> str:
    first_of_this = date.today().replace(day=1)
    last_month    = first_of_this - timedelta(days=1)
    return f"{last_month.month:02d}-{last_month.year}"

def run_step(cmd: list, label: str) -> tuple:
    """
    Run a subprocess, tee output to stdout in real time, and return
    (exit_code, captured_output_str).
    """
    sep = "=" * 60
    print(f"\n{sep}")
    print(f"  {label}")
    print(f"{sep}\n")

    # Pass UTF-8 encoding into the subprocess so its Unicode output survives
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

    lines = []
    with subprocess.Popen(
        cmd,
        cwd=HERE.parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        bufsize=1,
    ) as proc:
        for line in proc.stdout:
            print(line, end="", flush=True)
            lines.append(line)
        proc.wait()

    return proc.returncode, "".join(lines)

# -- Gmail helpers -------------------------------------------------------------

def _get_mail_provider():
    """Build the mail provider (backlog W9.4 — no raw Gmail service).

    ``config/tenant.json -> mail_provider`` selects the backend; purpose="om"
    resolves the O&M mailbox. Token lookup mirrors the old get_email_client:
    per-purpose token then the shared credentials file.
    """
    try:
        from core.providers.mail import get_mail_provider
        return get_mail_provider(purpose="om")
    except Exception as e:
        print(f"WARNING: Email client init failed: {e}")
        return None

EXIT_DOWNLOAD_FAILED = 3     # download-statements.py: a download attempt failed
EXIT_RENAME_SKIPPED = 4      # rename-statements.py: files left unidentified
_OK_RCS = (0, EXIT_DOWNLOAD_FAILED, EXIT_RENAME_SKIPPED)


def _count(pattern: str, text: str) -> int:
    import re
    m = re.search(pattern, text or "")
    return int(m.group(1)) if m else 0


def run_counts(step1_out: str, step2_out: str) -> dict:
    """What the two steps actually did, read from their own summaries."""
    downloaded, _ = _parse_summary(step1_out)
    return {
        "downloaded": len(downloaded),
        "failed": _count(r"Failed attempts:\s*(\d+)", step1_out),
        "filed": _count(r"Renamed & moved\s*:\s*(\d+)", step2_out),
        "unfiled": _count(r"Skipped\s*:\s*(\d+)", step2_out),
    }


def run_status(dry_run: bool, step1_rc: int, step2_rc: int, counts: dict,
               *, ran_download: bool = True, ran_rename: bool = True) -> str:
    """One word for the run. "COMPLETED" requires that something was handled and
    nothing went wrong: a run that downloaded and filed zero statements, or that
    left any failed or unfiled, is not a success."""
    if dry_run:
        return "DRY RUN"
    if step1_rc not in _OK_RCS or step2_rc not in _OK_RCS:
        return "FAILED"
    if counts["failed"] or counts["unfiled"] or step1_rc or step2_rc:
        return "INCOMPLETE"
    handled = (counts["downloaded"] if ran_download else 0) + (counts["filed"] if ran_rename else 0)
    if not handled:
        return "NO STATEMENTS"
    return "COMPLETED"


def run_subject(period: str, dry_run: bool, status: str, counts: dict) -> str:
    """The subject says what happened, in numbers — not just that a script ran."""
    prefix = "[DRY RUN] " if dry_run else ("" if status == "COMPLETED" else f"[{status}] ")
    return (f"{prefix}Bank Downloader — {period} — {counts['downloaded']} downloaded, "
            f"{counts['failed']} failed, {counts['filed']} filed, {counts['unfiled']} unfiled")


def final_exit_code(step1_rc: int, step2_rc: int) -> int:
    """Download failures (3) outrank unfiled files (4); a crash (anything else) is passed through."""
    for rc in (step1_rc, step2_rc):
        if rc not in _OK_RCS:
            return rc
    if step1_rc == EXIT_DOWNLOAD_FAILED:
        return EXIT_DOWNLOAD_FAILED
    return step2_rc


def _build_html(period: str, dry_run: bool,
                step1_rc: int, step1_out: str,
                step2_rc: int, step2_out: str,
                skipped: list, downloaded: list,
                log_text: str = "") -> str:
    now   = datetime.now().strftime("%B %d, %Y  %H:%M")
    counts = run_counts(step1_out, step2_out)
    status_text = run_status(dry_run, step1_rc, step2_rc, counts)
    color = "#27ae60" if status_text == "COMPLETED" else "#c0392b"
    if dry_run:
        color = "#e67e22"
    elif status_text == "NO STATEMENTS":
        color = "#e67e22"

    def _pre(text):
        # Escape HTML and wrap in a monospace block
        escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return f'<pre style="background:#f4f4f4;padding:12px;border-radius:4px;font-size:12px;line-height:1.5;overflow-x:auto;">{escaped}</pre>'

    downloaded_html = ""
    if downloaded:
        items = "".join(f"<li>{f}</li>" for f in downloaded)
        downloaded_html = f"<p><strong>Files downloaded ({len(downloaded)}):</strong><ul>{items}</ul></p>"

    skipped_html = ""
    if skipped:
        items = "".join(f"<li style='color:#c0392b'>{f}</li>" for f in skipped)
        skipped_html = f"<p><strong>Files skipped / errors ({len(skipped)}):</strong><ul>{items}</ul></p>"

    return f"""
<html><body style="font-family:-apple-system,Arial,sans-serif;color:#222;max-width:800px;margin:0 auto;padding:20px">
<h2 style="color:{color};border-bottom:2px solid {color};padding-bottom:8px">
  {COMPANY_NAME} -- Bank Statement Download: {status_text}
</h2>
<table style="width:100%;border-collapse:collapse;margin-bottom:20px">
  <tr><td style="padding:4px 12px 4px 0;color:#666;width:120px">Period</td>
      <td><strong>{period}</strong></td></tr>
  <tr><td style="padding:4px 12px 4px 0;color:#666">Run at</td>
      <td>{now}</td></tr>
  <tr><td style="padding:4px 12px 4px 0;color:#666">Step 1</td>
      <td style="color:{'#27ae60' if step1_rc==0 else '#c0392b'}">
        {'OK' if step1_rc==0 else f'INCOMPLETE (exit {step1_rc})' if step1_rc==EXIT_DOWNLOAD_FAILED else f'FAILED (exit {step1_rc})'}</td></tr>
  <tr><td style="padding:4px 12px 4px 0;color:#666">Step 2</td>
      <td style="color:{'#27ae60' if step2_rc==0 else '#c0392b'}">
        {'OK' if step2_rc==0 else f'INCOMPLETE (exit {step2_rc})' if step2_rc==EXIT_RENAME_SKIPPED else f'FAILED (exit {step2_rc})'}</td></tr>
</table>

{downloaded_html}
{skipped_html}

<h3>Step 1 — Download output</h3>
{_pre(step1_out or "(skipped)")}

<h3>Step 2 — Rename &amp; File output</h3>
{_pre(step2_out or "(skipped)")}

{"" if not log_text else f'<h3>Run Log</h3>{_pre(log_text)}'}

<p style="color:#888;font-size:12px;margin-top:24px;border-top:1px solid #eee;padding-top:12px">
  Sent by run_monthly.py -- {COMPANY_NAME} Bank Statement Downloader
</p>
</body></html>"""

def send_summary_email(period: str, dry_run: bool,
                       step1_rc: int, step1_out: str,
                       step2_rc: int, step2_out: str,
                       skipped: list, downloaded: list,
                       log_file: str = None):
    provider = _get_mail_provider()
    if not provider:
        print("\n  (Email skipped — mail credentials not available)")
        return

    counts = run_counts(step1_out, step2_out)
    status = run_status(dry_run, step1_rc, step2_rc, counts)
    subject = internal_subject(run_subject(period, dry_run, status, counts))

    log_text = ""
    if log_file:
        try:
            log_text = Path(log_file).read_text(encoding="utf-8", errors="replace")
        except Exception:
            log_text = "(log unavailable)"

    html = _build_html(period, dry_run, step1_rc, step1_out,
                       step2_rc, step2_out, skipped, downloaded,
                       log_text=log_text)

    # send_message applies internal_subject() (hard rule) and carries the HTML
    # body structurally (W9.3) — no manual MIME assembly.
    try:
        provider.send_message(
            to=REPORT_TO,
            subject=subject,
            body="Bank statement download summary — see HTML.",
            html_body=html,
            from_addr=REPORT_TO,
        )
        print(f"\n  Email sent to {REPORT_TO}")
    except Exception as exc:
        print(f"\n  Email failed: {exc}")

def _parse_summary(output: str) -> tuple:
    """Extract downloaded filenames and skipped entries from step output."""
    downloaded, skipped = [], []
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Renamed & moved") or "Saved:" in stripped:
            continue
        if stripped.startswith("✓") and ".pdf" in stripped:
            downloaded.append(stripped.lstrip("✓ ").strip())
        elif stripped.startswith("✗") and ".pdf" in stripped:
            skipped.append(stripped.lstrip("✗ ").strip())
    return downloaded, skipped

# -- Main ----------------------------------------------------------------------

def main() -> int:
    default_start = prev_month_str()

    parser = argparse.ArgumentParser(
        description=f"{COMPANY_NAME} -- full monthly statement workflow (download -> rename -> file).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview only -- no files downloaded or moved.")
    parser.add_argument("--no-email", action="store_true",
                        help="(ignored — email is always sent)")

    step = parser.add_mutually_exclusive_group()
    step.add_argument("--download-only", action="store_true",
                      help="Run Step 1 (download) only; skip rename/file step.")
    step.add_argument("--rename-only", action="store_true",
                      help="Run Step 2 (rename/file) only; skip download step.")

    dl_group = parser.add_argument_group("download options (Step 1)")
    dl_group.add_argument("--bank", choices=["bank_1", "bank_2", "bank_3", "bank_4"],
                          help="Limit download to one bank (default: all banks).")
    dl_group.add_argument("--start-date", metavar="MM-YYYY", default=default_start,
                          help=f"First statement month (default: {default_start}).")
    dl_group.add_argument("--end-date", metavar="MM-YYYY", default=None,
                          help="Last statement month (default: same as --start-date).")
    dl_group.add_argument("--account", metavar="LAST4",
                          help="Filter to a single account by last-4 digits.")

    rn_group = parser.add_argument_group("rename options (Step 2)")
    rn_group.add_argument("--staging", metavar="DIR",
                          help="Override staging folder (default: from bank-config.json).")

    args = parser.parse_args()

    period = args.start_date if not args.end_date else f"{args.start_date} -> {args.end_date}"
    logger, log_file = setup_logging(period)

    # -- Build sub-commands ----------------------------------------------------
    dl_cmd = [sys.executable, str(DOWNLOAD), "--start-date", args.start_date]
    if args.end_date:   dl_cmd += ["--end-date", args.end_date]
    if args.bank:       dl_cmd += ["--bank", args.bank]
    if args.account:    dl_cmd += ["--account", args.account]
    if args.dry_run:    dl_cmd += ["--dry-run"]

    rn_cmd = [sys.executable, str(RENAME)]
    if args.dry_run:    rn_cmd += ["--dry-run"]
    if args.staging:    rn_cmd += ["--staging", args.staging]

    # -- Header ----------------------------------------------------------------
    mode   = "DRY RUN -- " if args.dry_run else ""
    step_s = " (download only)" if args.download_only else \
             " (rename only)"   if args.rename_only   else ""
    sep    = "=" * 60

    logger.info("=" * 60)
    logger.info(f"{COMPANY_NAME} -- Monthly Statement Workflow")
    logger.info(f"Period : {period}")
    logger.info(f"Mode   : {mode}Step 1 -> Step 2{step_s}")
    logger.info("=" * 60)

    print(f"\n{sep}")
    print(f"  {COMPANY_NAME} -- Monthly Statement Workflow")
    print(f"  Period : {period}")
    print(f"  Mode   : {mode}Step 1 -> Step 2{step_s}")
    print(sep)

    step1_rc, step1_out = 0, ""
    step2_rc, step2_out = 0, ""

    # -- Step 1: Download ------------------------------------------------------
    if not args.rename_only:
        step1_rc, step1_out = run_step(dl_cmd, f"Step 1 of 2 -- Download ({period})")
        if step1_rc == EXIT_DOWNLOAD_FAILED:
            # Some downloads failed, others may have landed in staging: carry on
            # and file those, then report the run as incomplete.
            logger.warning("Step 1 finished with failed download attempts (exit 3)")
            print("\n  !  Step 1 finished with FAILED download attempts — continuing to "
                  "Step 2 for what did download.")
        elif step1_rc != 0:
            logger.error(f"Step 1 FAILED (exit {step1_rc})")
            print(f"\n  X  download_statements.py exited with code {step1_rc}.")
            print("     Fix errors above before running Step 2.")
            send_summary_email(period, args.dry_run,
                               step1_rc, step1_out, 0, "", [], [],
                               log_file=log_file)
            sys.exit(step1_rc)
        else:
            logger.info("Step 1 complete OK")
            print("\n  OK  Step 1 complete.")

    # -- Step 2: Rename / file -------------------------------------------------
    if not args.download_only:
        step2_rc, step2_out = run_step(rn_cmd, "Step 2 of 2 -- Rename & File")
        if step2_rc == EXIT_RENAME_SKIPPED:
            logger.warning("Step 2 left files it could not identify (exit 4)")
            print("\n  !  Step 2 left unidentified files in staging — a human must name them.")
        elif step2_rc != 0:
            logger.error(f"Step 2 FAILED (exit {step2_rc})")
            print(f"\n  X  rename_statements.py exited with code {step2_rc}.")
            send_summary_email(period, args.dry_run,
                               step1_rc, step1_out, step2_rc, step2_out, [], [],
                               log_file=log_file)
            sys.exit(step2_rc)
        else:
            logger.info("Step 2 complete OK")
            print("\n  OK  Step 2 complete.")

    # -- Footer ----------------------------------------------------------------
    counts = run_counts(step1_out, step2_out)
    status = run_status(args.dry_run, step1_rc, step2_rc, counts,
                        ran_download=not args.rename_only, ran_rename=not args.download_only)
    done = (f"{status} -- {period}: {counts['downloaded']} downloaded, "
            f"{counts['failed']} failed, {counts['filed']} filed, {counts['unfiled']} unfiled")
    logger.info(done)
    print(f"\n{sep}")
    print(f"  {done}")
    print(sep)

    # -- Email summary (always sent) ------------------------------------------
    print("\n  Sending summary email ...")
    dl_files, dl_skip = _parse_summary(step1_out)
    rn_files, rn_skip = _parse_summary(step2_out)
    send_summary_email(
        period     = period,
        dry_run    = args.dry_run,
        step1_rc   = step1_rc,
        step1_out  = step1_out,
        step2_rc   = step2_rc,
        step2_out  = step2_out,
        skipped    = dl_skip + rn_skip,
        downloaded = dl_files + rn_files,
        log_file   = log_file,
    )

    rc = final_exit_code(step1_rc, step2_rc)
    if rc:
        print(f"\n  Exit codes: 0 = complete, {EXIT_DOWNLOAD_FAILED} = a download attempt "
              f"failed, {EXIT_RENAME_SKIPPED} = files left unidentified, 1 = crashed.")
    print()
    return rc

from core.logging_config import configure_logging
from core.email_subject import internal_subject
configure_logging()

if __name__ == "__main__":
    sys.exit(main())
