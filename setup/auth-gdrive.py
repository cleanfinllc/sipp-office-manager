#!/usr/bin/env python3
"""setup/auth-gdrive.py — (re)mint credentials/gdrive-token.json (Gmail + Drive).

This is the shared Google Drive OAuth token used by GDriveFileStore for every
Drive-backed agent (file_renamer, ap_checker, ar_checker, om_manager, ...).
Run it whenever a Drive call fails with "Token has been expired or revoked".

Usage:
    python setup/auth-gdrive.py               # browser consent → writes the token
    python setup/auth-gdrive.py --check-only  # exit 0 if the token is valid
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT      = Path(__file__).resolve().parent.parent
CLIENT_SECRETS = REPO_ROOT / "credentials" / "credentials.json"
TOKEN_PATH     = REPO_ROOT / "credentials" / "gdrive-token.json"

# 'drive' (not drive.file): the Drive folders + PDFs are pre-existing, so the
# app-created-only drive.file scope is insufficient. Gmail scope matches the
# existing shared token so other consumers keep working.
SCOPES = [
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/drive",
]


def _check() -> int:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not TOKEN_PATH.exists():
        print(f"No token at {TOKEN_PATH}")
        return 1
    granted = set(json.loads(TOKEN_PATH.read_text()).get("scopes") or [])
    if not set(SCOPES).issubset(granted):
        print(f"Token missing required scopes. Has: {sorted(granted)}")
        return 1
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if creds and creds.valid:
        print("Token valid.")
        return 0
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN_PATH.write_text(creds.to_json())
            print("Token refreshed.")
            return 0
        except Exception as e:
            print(f"Refresh failed: {e}")
            return 1
    return 1


def main() -> None:
    parser = argparse.ArgumentParser(description="(re)mint credentials/gdrive-token.json")
    parser.add_argument("--check-only", action="store_true",
                        help="Exit 0 if the token exists, has both scopes, and is valid.")
    args = parser.parse_args()

    if args.check_only:
        sys.exit(_check())

    if not CLIENT_SECRETS.exists():
        sys.exit(f"OAuth client secrets not found: {CLIENT_SECRETS}\n"
                 f"Copy credentials.json into credentials/ from the shared vault.")

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRETS), SCOPES)
    print("\nStarting a local consent server. A browser may open automatically;")
    print("if not, copy the URL printed below into any browser and approve access.")
    print("After you approve, the browser redirects back to localhost and this")
    print("finishes automatically.\n")
    creds = flow.run_local_server(port=0, open_browser=False, prompt="consent")

    TOKEN_PATH.write_text(creds.to_json())
    print(f"\n[OK] Wrote {TOKEN_PATH}")

    # Verify Drive access on the fresh token.
    try:
        from googleapiclient.discovery import build
        svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        about = svc.about().get(fields="user(emailAddress)").execute()
        print(f"[OK] Google Drive access as: {about['user']['emailAddress']}")
    except Exception as e:
        print(f"[WARN] Token written but Drive verify failed: {e}")


if __name__ == "__main__":
    main()
