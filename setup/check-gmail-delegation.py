#!/usr/bin/env python3
"""
check-gmail-delegation.py — Verify service-account Gmail auth end to end.

Prints the exact values a Workspace super-admin needs (numeric client ID and the
scope string), then proves impersonation works for each agent mailbox by calling
users.getProfile as that user. Read-only: sends nothing, writes nothing.

Usage:
    python3 setup/check-gmail-delegation.py            # show admin values + probe
    python3 setup/check-gmail-delegation.py --admin    # show admin values only
    python3 setup/check-gmail-delegation.py --purpose ar
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.google_delegation import (  # noqa: E402
    MODE_SERVICE_ACCOUNT,
    build_gmail_service,
    delegated_subject,
    delegation_error_hint,
    gmail_auth_mode,
    sa_key_path,
)

PURPOSES = ["om", "ap", "ar", "cash", "invoicing", "file-renamer"]
GMAIL_SCOPE = "https://mail.google.com/"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"


def show_admin_values() -> bool:
    """Print what the Workspace admin must authorize. False if the key is missing."""
    key = sa_key_path()
    print("== Workspace admin values ==")
    if key is None:
        print("  [X] No service-account key found.")
        print("      Set GMAIL_SA_KEY_FILE or GOOGLE_APPLICATION_CREDENTIALS, or place")
        print("      the key at credentials/sipp-runner-key.json")
        return False

    data = json.loads(key.read_text())
    print(f"  key file    : {key}")
    print(f"  service acct: {data.get('client_email')}")
    print(f"  CLIENT ID   : {data.get('client_id')}      <- paste this in Admin console")
    print(f"  SCOPES      : {GMAIL_SCOPE},{DRIVE_SCOPE}")
    print()
    print("  Admin console -> Security -> Access and data control -> API controls")
    print("  -> Manage Domain Wide Delegation -> Add new")
    return True


def probe(purpose: str) -> bool:
    """Impersonate the mailbox for `purpose` and report which account we reached."""
    subject = delegated_subject(purpose)
    if not subject:
        print(f"  [X] {purpose:9} no mailbox configured (gmail_delegated_user)")
        return False
    try:
        svc = build_gmail_service([GMAIL_SCOPE], purpose)
        profile = svc.users().getProfile(userId="me").execute()
    except Exception as exc:
        print(f"  [X] {purpose:9} {subject}")
        print(f"      {delegation_error_hint(purpose, exc)}")
        return False

    reached = profile.get("emailAddress", "")
    if reached.lower() != subject.lower():
        print(f"  [X] {purpose:9} reached {reached}, expected {subject}")
        return False
    print(f"  [OK] {purpose:9} {reached}  ({profile.get('messagesTotal', '?')} messages)")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Gmail domain-wide delegation")
    parser.add_argument("--admin", action="store_true",
                        help="Print the admin-console values and exit")
    parser.add_argument("--purpose", choices=PURPOSES,
                        help="Probe a single purpose instead of all")
    args = parser.parse_args()

    have_key = show_admin_values()
    if args.admin:
        sys.exit(0 if have_key else 1)
    if not have_key:
        sys.exit(1)

    mode = gmail_auth_mode()
    print(f"\n== Impersonation probe ==  (tenant gmail_auth = {mode})")
    if mode != MODE_SERVICE_ACCOUNT:
        print("  Note: agents still use OAuth tokens. Probing anyway — set")
        print('  "gmail_auth": "service_account" in config/local/tenant.json to switch.')

    targets = [args.purpose] if args.purpose else PURPOSES
    results = {p: probe(p) for p in targets}

    bad = [p for p, ok in results.items() if not ok]
    if bad:
        print(f"\nFailed: {', '.join(bad)}")
        print("See docs/gmail-service-account.md for the full setup.")
        sys.exit(1)
    print("\nAll probes succeeded — delegation is working.")
    sys.exit(0)


if __name__ == "__main__":
    main()
