#!/usr/bin/env python3
"""
Step 1 -- Monthly PPA Invoicing Pipeline
=========================================
Download the Site Uptime Report from Gmail on the 1st of each month.

This script:
  - Authenticates via the provider-neutral MailProvider (W9.4/W11.4)
  - Searches for the most recent Site Uptime Report email
  - Downloads the .xlsx attachment
  - Saves it to a date-stamped output directory for Step 2 processing

Usage:
    python 1_download_uptime_report.py [--month YYYY-MM] [--output-dir OUTPUT_DIR]

    --month       Override the target month (default: previous calendar month)
    --output-dir  Directory to save the downloaded report (default: ../downloads/)

W11.4: this script previously used the raw Gmail API (users().messages().list
with a `has:attachment`/`after:`/`before:` query string). Those operators are
Gmail-only and return ZERO rows silently on Microsoft Graph. The search now
uses the protocol's structured fetch_messages params (has_attachments /
after / before) plus the portable subject:/from: query subset, so the same
script runs on Gmail or Microsoft 365.
"""

import argparse
import json
import structlog
import sys
from datetime import date, datetime
from dateutil.relativedelta import relativedelta
from pathlib import Path

# -- Configuration ------------------------------------------------------------

# Mail auth belongs to get_mail_provider(purpose="invoicing") — no credential
# constants here (W9.4/W11.4).

# -- Company config -----------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.config_loader import get_config
_company   = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))
GMAIL_ACCOUNT = _company.get("gmail", {}).get("from_email", _company.get("admin_email", ""))

# Search terms to identify the Site Uptime Report email
# Adjust subject keywords to match what AlsoEnergy / your monitoring platform sends
REPORT_SUBJECT_KEYWORDS = [f"{COMPANY_NAME} - Site Uptime Report", "Site Uptime Report", "Uptime Report"]
REPORT_SENDER_KEYWORDS  = []          # e.g. ["alsoenergy.com", "monitoring@"] -- leave empty to match any sender
ATTACHMENT_EXTENSION    = ".xlsx"

# -- Logging ------------------------------------------------------------------

log = structlog.get_logger(__name__)

# -- Mail client --------------------------------------------------------------

def get_mail_client():
    """
    Return the provider-neutral MailProvider for invoicing (W11.4).

    Used to be a raw Gmail service object with inline OAuth + token cache. The
    factory honours tenant.json -> mail_provider and resolves purpose="invoicing"
    to the right credential / mailbox on both backends (Gmail or Microsoft 365).
    """
    from core.providers.mail import get_mail_provider
    try:
        return get_mail_provider(purpose="invoicing")
    except Exception as exc:
        log.error(f"Mail auth failed: {exc}")
        return None

# -- Mail search (W11.4: structured params, not Gmail-only operators) ---------

def build_search_inputs(target_month: date) -> tuple[str, str, str]:
    """
    Build portable search inputs for the Site Uptime Report for a given month.

    The report for month M is generated and emailed on the 1st of month M+1.
    We search a +/-5 day window around that delivery date. subject:/from: stay
    in the portable query subset; has:attachment and after:/before: become the
    structured fetch_messages params (has_attachments / after / before).
    """
    delivery_date = (target_month.replace(day=1) + relativedelta(months=1))
    after         = (delivery_date - relativedelta(days=3)).strftime("%Y/%m/%d")
    before        = (delivery_date + relativedelta(days=5)).strftime("%Y/%m/%d")

    log.info(f"Expecting report email around: {delivery_date.strftime('%Y-%m-%d')} "
             f"(searching {after} -> {before})")

    subject_clause = " OR ".join(
        f'subject:"{kw}"' for kw in REPORT_SUBJECT_KEYWORDS
    )
    if REPORT_SENDER_KEYWORDS:
        sender_clause = " OR ".join(f"from:{s}" for s in REPORT_SENDER_KEYWORDS)
        subject_clause = f"({subject_clause}) ({sender_clause})"

    log.info(f"Query: {subject_clause!r} | has_attachments=True | {after}..{before}")
    return subject_clause, after, before

def find_report_message(client, target_month: date):
    """
    Search for the Site Uptime Report email via the provider-neutral protocol.
    Returns the most recent MailMessage, or None if not found.
    """
    query, after, before = build_search_inputs(target_month)

    try:
        page = client.fetch_messages(
            query=query, max_results=10,
            has_attachments=True, after=after, before=before,
        )
    except Exception as e:
        log.error(f"Mail search error: {e}")
        raise

    messages = page.messages
    if not messages:
        log.warning(f"No Site Uptime Report email found for {target_month.strftime('%B %Y')}")
        log.warning("Check that REPORT_SUBJECT_KEYWORDS matches the actual email subject.")
        return None

    log.info(f"Found {len(messages)} candidate message(s) -- using the most recent.")
    return messages[0]  # already sorted newest-first by the provider

# -- Attachment download (W11.4: fetch_attachments replaces the parts walk) ----

def find_xlsx_attachment(client, message_id: str) -> tuple[str, bytes] | None:
    """
    Return (filename, content) for the first .xlsx attachment, or None.

    fetch_attachments is provider-neutral on both backends — the Gmail-only
    payload.parts walk this script used is gone (W11.4).
    """
    try:
        for att in client.fetch_attachments(message_id):
            if att.filename.lower().endswith(ATTACHMENT_EXTENSION):
                return att.filename, att.content
    except Exception as e:
        log.error(f"Attachment fetch failed: {e}")
    return None

# -- Main ---------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description=f"Download the {COMPANY_NAME} Site Uptime Report from the mail provider"
    )
    parser.add_argument(
        "--month",
        type=lambda s: datetime.strptime(s, "%Y-%m").date(),
        default=None,
        metavar="YYYY-MM",
        help="Target month for the report (default: previous calendar month)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).parent.parent / "downloads",
        metavar="DIR",
        help="Directory to save the downloaded report (default: ../downloads/)",
    )
    args = parser.parse_args()

    # Determine target month (default: previous month)
    if args.month:
        target_month = args.month
    else:
        today = date.today()
        target_month = (today.replace(day=1) - relativedelta(months=1))

    log.info(f"Target report month: {target_month.strftime('%B %Y')}")
    log.info(f"Output directory: {args.output_dir}")

    # Ensure output directory exists
    args.output_dir.mkdir(parents=True, exist_ok=True)

    # Authenticate via the provider-neutral factory
    log.info(f"Authenticating as {GMAIL_ACCOUNT}...")
    client = get_mail_client()
    if client is None:
        sys.exit(1)
    log.info("Authentication successful.")

    # Search for the report email
    msg = find_report_message(client, target_month)
    if not msg:
        log.error("Aborting -- report email not found. Check subject keywords and date range.")
        sys.exit(1)

    msg_id  = msg.message_id
    msg_date = None
    if msg.date:
        try:
            msg_date = datetime.fromisoformat(str(msg.date).replace("Z", "+00:00"))
        except ValueError:
            msg_date = None
    msg_date_log = msg_date.strftime("%Y-%m-%d %H:%M") if msg_date else "(unknown)"
    log.info(f"Found email dated: {msg_date_log}")
    log.info(f"Email subject: {msg.subject}")

    # Find .xlsx attachment
    attachment_info = find_xlsx_attachment(client, msg_id)
    if not attachment_info:
        log.error("No .xlsx attachment found in this email.")
        log.error(f"Message ID: {msg_id} -- please check it manually in the mailbox.")
        sys.exit(1)

    original_filename, content = attachment_info
    log.info(f"Found attachment: {original_filename}")

    # Build output filename: YYYY-MM_site_uptime_report.xlsx
    output_filename = f"{target_month.strftime('%Y-%m')}_site_uptime_report.xlsx"
    output_path = args.output_dir / output_filename

    # Check for existing file
    if output_path.exists():
        log.warning(f"File already exists: {output_path} -- overwriting.")

    # Save
    log.info("Downloading attachment...")
    output_path.write_bytes(content)
    log.info(f"Saved {len(content):,} bytes -> {output_path}")

    # Write a metadata sidecar for the next step
    metadata = {
        "downloaded_at": datetime.now().isoformat(),
        "target_month": target_month.strftime("%Y-%m"),
        "source_email_id": msg_id,
        "source_email_subject": msg.subject,
        "source_email_date": msg.date,
        "original_filename": original_filename,
        "saved_as": str(output_path),
        "file_size_bytes": len(content),
    }
    meta_path = args.output_dir / f"{target_month.strftime('%Y-%m')}_download_metadata.json"
    meta_path.write_text(json.dumps(metadata, indent=2))
    log.info(f"Metadata saved -> {meta_path}")

    print(f"\n{'='*60}")
    print("  Report downloaded successfully!")
    print(f"  Month:  {target_month.strftime('%B %Y')}")
    print(f"  File:   {output_path}")
    print(f"{'='*60}")
    print("\nNext step -- run:")
    print(f"  python 2_process_uptime_report.py --input {output_path}")

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()