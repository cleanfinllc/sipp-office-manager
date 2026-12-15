"""
setup-auth.py — One-time OAuth2 authentication for the O&M Manager token.

Re-mints credentials/token-om.json with BOTH Gmail and Google Drive scopes.
The weekly invoice scanner (fetch-new-invoices.py) reads the Drive `Invoices/`
folder via GDriveFileStore, which needs the Drive scope — the daily Gmail-only
token-om is insufficient and produces an HttpError 403 "insufficient
authentication scopes".

Run this once on the host (opens a browser / WSL2 manual flow), then upload the
refreshed token to Secret Manager so cloud jobs pick it up:

    python modules/om-manager/scripts/setup-auth.py
    python deploy.py --stack <customer> --cloud gcp --action secrets

Usage:
    python modules/om-manager/scripts/setup-auth.py
    python modules/om-manager/scripts/setup-auth.py --check-only
"""

import argparse
import json
import os
import sys

from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

# Same scope set AP uses — the Drive scope is what the daily token-om lacks.
# 'drive' (not drive.file): the Invoices folder + PDFs are pre-existing, so the
# app-created-only drive.file scope is insufficient.
SCOPES = [
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/drive",
]

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.config_loader import module_config_path
CONFIG_PATH  = module_config_path("om-manager", "om-config.json")


def _resolve(path_from_config: str) -> str:
    """Resolve a config path (relative to PROJECT_ROOT) to an absolute path."""
    return os.path.normpath(os.path.join(PROJECT_ROOT, path_from_config))


def main():
    parser = argparse.ArgumentParser(description="O&M Gmail+Drive OAuth2 setup")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Exit 0 if token has both scopes and is valid, exit 1 otherwise",
    )
    args = parser.parse_args()

    with open(CONFIG_PATH) as f:
        config = json.load(f)

    token_path = _resolve(config["email"]["token_file"])
    creds_path = _resolve(config["email"]["credentials_file"])

    if args.check_only:
        if not os.path.exists(token_path):
            sys.exit(1)
        # Read GRANTED scopes from the token file directly — passing scopes to
        # from_authorized_user_file echoes the requested set back into
        # creds.scopes, so it can't tell us what was actually consented.
        with open(token_path) as f:
            granted = set(json.load(f).get("scopes") or [])
        if not set(SCOPES).issubset(granted):
            print(f"Token missing required scopes. Has: {sorted(granted)}")
            sys.exit(1)
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
        if creds and creds.valid:
            sys.exit(0)
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                with open(token_path, "w") as f:
                    f.write(creds.to_json())
                sys.exit(0)
            except Exception:
                pass
        sys.exit(1)

    if not os.path.exists(creds_path):
        print(f"\n[X] OAuth client credentials.json not found at: {creds_path}")
        print("    Copy it from the shared credentials/ folder at repo root.")
        sys.exit(1)

    # Always force a fresh consent so the Drive scope is added even when an old
    # Gmail-only token-om.json is already present.
    import platform
    import pathlib
    is_wsl = (
        "microsoft" in platform.uname().release.lower()
        or pathlib.Path("/proc/sys/fs/binfmt_misc/WSLInterop").exists()
    )

    flow = InstalledAppFlow.from_client_secrets_file(creds_path, SCOPES)
    if is_wsl:
        # Google deprecated the OOB flow. Use a localhost redirect: the browser
        # redirects to http://localhost/?code=... (fails to load — that's fine);
        # the user pastes the full address-bar URL back here.
        flow.redirect_uri = "http://localhost"
        auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
        print("\n[!] WSL2 detected — using manual auth flow.")
        print("    Open this URL in your Windows browser:\n")
        print(f"    {auth_url}\n")
        print("    After approving, your browser will try to load http://localhost/?code=...")
        print("    Copy the FULL URL from the address bar and paste it below.")
        redirect_url = input("    Full redirect URL: ").strip()
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # localhost redirect is HTTP
        flow.fetch_token(authorization_response=redirect_url)
        creds = flow.credentials
    else:
        print("\nOpening browser for OAuth2 consent...")
        creds = flow.run_local_server(port=0, prompt="consent")

    with open(token_path, "w") as f:
        f.write(creds.to_json())
    print(f"\n[OK] Token saved to: {token_path}")

    _verify_access(creds)


def _verify_access(creds: Credentials):
    """Sanity check — verify both Gmail and Drive access on the new token."""
    print("\n-- Verifying access --")
    try:
        gmail = build("gmail", "v1", credentials=creds, cache_discovery=False)
        profile = gmail.users().getProfile(userId="me").execute()
        print(f"  [OK] Gmail account: {profile.get('emailAddress')}")
    except Exception as exc:
        print(f"  [X] Gmail check failed: {exc}")

    try:
        drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        about = drive.about().get(fields="user(emailAddress)").execute()
        print(f"  [OK] Drive access: {about.get('user', {}).get('emailAddress')}")
    except Exception as exc:
        print(f"  [X] Drive check failed: {exc}")

    print(
        "\n[OK] Setup complete. Upload the refreshed token to Secret Manager:\n"
        "     python deploy.py --stack <customer> --cloud gcp --action secrets\n"
    )


if __name__ == "__main__":
    main()
