"""
Step 3 — Email Cash Management Report

Sends (or drafts) an email with the Excel report attached.
Reuses the Gmail OAuth2 credentials from the invoicing project, or uses its own
token file (scripts/token-cash.json).

Usage:
  python scripts/3_email_report.py --month 2026-05           # save as draft
  python scripts/3_email_report.py --month 2026-05 --send    # send immediately
"""

import argparse
import json
import sys
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

# Ensure repo root is on sys.path so `core` is importable when this script
# is run as a subprocess from any working directory.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.providers.mail import get_mail_provider
from core.providers.mail.base import MailAttachment

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR    = Path(__file__).parent.parent
SCRIPT_DIR  = Path(__file__).parent

# -- Company config -----------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))
from core.config_loader import get_config, module_config_path
from core.email_subject import internal_subject
_company     = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))
ADMIN_EMAIL  = _company.get("admin_email", "")
from core.mail_recipients import internal_report_to
REPORT_TO    = internal_report_to(_company)

# OAuth2 credentials — reuse from invoicing project if this project has none
CREDENTIALS_FILE = SCRIPT_DIR / "credentials.json"
if not CREDENTIALS_FILE.exists():
    invoicing_creds = Path(__file__).parent.parent.parent.parent / "credentials" / "credentials.json"
    if invoicing_creds.exists():
        CREDENTIALS_FILE = invoicing_creds

CREDS_DIR  = Path(__file__).resolve().parent.parent.parent.parent / "credentials"

def month_label(month_str: str) -> str:
    dt = datetime.strptime(month_str, "%Y-%m")
    return dt.strftime("%B %Y")

def _read_log(base_dir: Path, month: str) -> str:
    log_file = base_dir / "logs" / f"{month}_cash_management.log"
    try:
        return log_file.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return "(log unavailable)"

def _read_balance_errors(base_dir: Path, month: str) -> list:
    """Read fetch errors from the balance JSON file."""
    bal_file = base_dir / "balances" / f"{month}_balances.json"
    try:
        with open(bal_file, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("errors", [])
    except Exception:
        return []

def build_email(month: str, report_path: Path, config: dict) -> MIMEMultipart:
    to_addr   = config.get("report_email", REPORT_TO)
    from_addr = config.get("from_email",   ADMIN_EMAIL)
    label     = month_label(month)

    # Read fetch errors from balance JSON
    fetch_errors = _read_balance_errors(BASE_DIR, month)

    # Build subject - flag if there were fetch errors
    if fetch_errors:
        subject = internal_subject(
            f"Cash Management  {label} [WARNING: {len(fetch_errors)} balance fetch error(s)]")
    else:
        subject = internal_subject(f"Cash Management  {label}")

    plain_body = (
        f"Hi,\n\n"
        f"Please find attached the monthly cash management analysis for {label}.\n\n"
        f"The report covers all 8 LLCs and shows current control and operating balances "
        f"against the lease / loan payments due on the 25th.\n\n"
        f"Review the Summary tab for any shortfalls (highlighted in red) or low-buffer "
        f"warnings (highlighted in yellow) that require attention before the payment date.\n\n"
    )
    if fetch_errors:
        plain_body += (
            "WARNING  The following balance(s) could not be fetched automatically:\n\n"
        )
        for err in fetch_errors:
            plain_body += f"  - {err}\n"
        plain_body += (
            "\nThese LLCs may show $0 or stale balances. Please verify manually.\n\n"
        )
    plain_body += f"Best regards,\n{COMPANY_NAME} Automated Pipeline"

    log_text = _read_log(BASE_DIR, month)

    def _esc(s):
        a, l, g, p, sc = chr(38), chr(60), chr(62), chr(35), chr(59)
        return s.replace(a, f"{a}{p}amp{sc}").replace(l, f"{a}{p}lt{sc}").replace(g, f"{a}{p}gt{sc}")

    # Build errors HTML block
    errors_html = ""
    if fetch_errors:
        error_items = "".join(f"<li>{_esc(err)}</li>" for err in fetch_errors)
        errors_html = f"""
<div style="background:#fff3cd;border:1px solid #ffc107;border-radius:6px;padding:14px 18px;margin:18px 0">
  <h3 style="color:#856404;margin:0 0 8px 0">Balance Fetch Errors</h3>
  <p style="margin:0 0 8px 0;color:#856404">
    The following {len(fetch_errors)} account(s) could not be fetched automatically.
    These LLCs may show $0 or stale balances  please verify manually.
  </p>
  <ul style="margin:0;padding-left:20px;color:#664d03">
    {error_items}
  </ul>
</div>"""

    html_body = f"""
<html><body style="font-family:-apple-system,Arial,sans-serif;color:#222;max-width:800px;margin:0 auto;padding:20px">
<p>Hi,</p>
<p>Please find attached the monthly cash management analysis for <strong>{label}</strong>.</p>
<p>The report covers all 8 LLCs and shows current control and operating balances
against the lease / loan payments due on the 25th.</p>
<p>Review the <strong>Summary</strong> tab for any shortfalls (highlighted in red) or low-buffer
warnings (highlighted in yellow) that require attention before the payment date.</p>
{errors_html}
<p>Best regards,<br>{COMPANY_NAME} Automated Pipeline</p>
<hr style="border:none;border-top:1px solid #ddd;margin:24px 0">
<h3 style="color:#444;margin-bottom:8px">Run Log</h3>
<pre style="background:#f4f4f4;padding:12px;border-radius:4px;font-size:11px;line-height:1.5;overflow-x:auto;white-space:pre-wrap">{_esc(log_text)}</pre>
</body></html>"""

    msg = MIMEMultipart("mixed")
    msg["From"]    = from_addr
    msg["To"]      = to_addr
    msg["Subject"] = subject

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain_body, "plain"))
    alt.attach(MIMEText(html_body, "html"))
    msg.attach(alt)

    with open(report_path, "rb") as f:
        part = MIMEApplication(f.read(), _subtype="xlsx")
        part.add_header("Content-Disposition", "attachment",
                        filename=report_path.name)
    msg.attach(part)

    return msg, plain_body, html_body

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--month",   required=True)
    parser.add_argument("--send",    action="store_true", help="Send immediately; default is draft")
    args = parser.parse_args()

    report_file = BASE_DIR / "reports" / f"{args.month}_cash_management.xlsx"
    if not report_file.exists():
        print(f"ERROR: Report not found: {report_file}")
        print("Run Step 2 first to generate the report.")
        sys.exit(1)

    config_file = module_config_path("cash-management", "bank-config.json")
    with open(config_file, encoding="utf-8") as f:
        config = json.load(f)

    msg, plain_body, html_body = build_email(args.month, report_file, config)
    report_bytes = report_file.read_bytes()
    attachment = MailAttachment(
        filename=report_file.name,
        content=report_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    # Cash management has no mailbox of its own: with no token-cash.json it
    # borrows the O&M token rather than the shared credentials file, which is
    # what token_fallbacks declares.
    provider = get_mail_provider(purpose="cash", token_fallbacks=("om",))
    to_addr   = config.get("report_email", REPORT_TO)

    if args.send:
        # send_message applies internal_subject() (hard rule: internal admin mail).
        # build_email already applied internal_subject() to msg["Subject"], so the
        # prefix is idempotent on re-application.
        # html_body (backlog W9.3): the report HTML was built and then discarded
        # at this call since W3.5 — send_message(body=plain_body) dropped it and
        # the report went out as plain text. Pass it through to keep the HTML.
        msg_id = provider.send_message(
            to=to_addr,
            subject=msg["Subject"],
            body=plain_body,
            html_body=html_body,
            attachments=[attachment],
            from_addr=msg["From"],
        )
        print(f"✓ Email SENT  (message id: {msg_id})")
        print(f"  Subject: {msg['Subject']}")
    else:
        draft = provider.create_draft(
            to=to_addr,
            subject=msg["Subject"],
            body=plain_body,
            html_body=html_body,
            attachments=[attachment],
            from_addr=msg["From"],
        )
        print(f"✓ Draft SAVED (draft id: {draft.draft_id})")
        print(f"  Subject: {msg['Subject']}")
        print("  Review and send from Gmail.")

if __name__ == "__main__":
    main()
