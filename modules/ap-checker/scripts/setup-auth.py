"""
setup_auth.py — One-time OAuth2 authentication for Gmail.

Run this once before the first pipeline run. It opens a browser window,
prompts you to authorise access to your Gmail account, and saves
the token to scripts/token-ap.json.

Usage:
    python scripts/setup_auth.py
"""

import json
import structlog
import os
import sys

from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

logger = structlog.get_logger(__name__)

SCOPES = [
    "https://mail.google.com/",
    # 'drive' scope required: inbox folder and PDFs are pre-existing; drive.file insufficient
    "https://www.googleapis.com/auth/drive",
]

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPTS_DIR)
REPO_ROOT = os.path.dirname(os.path.dirname(PROJECT_ROOT))

# Add repo root so `core.*` imports resolve when script is run directly
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.config_loader import module_config_path
CONFIG_PATH = module_config_path("ap-checker", "ap-config.json")

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Gmail OAuth2 setup")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Exit 0 if token is valid, exit 1 if it needs refresh (unattended preflight)",
    )
    args = parser.parse_args()

    with open(CONFIG_PATH) as f:
        config = json.load(f)

    if args.check_only:
        token_path = os.path.join(PROJECT_ROOT, config["gmail"]["token_path"])
        if not os.path.exists(token_path):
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

    creds_path = os.path.join(PROJECT_ROOT, config["gmail"]["credentials_path"])
    token_path = os.path.join(PROJECT_ROOT, config["gmail"]["token_path"])

    if not os.path.exists(creds_path):
        print(f"\n❌ credentials.json not found at: {creds_path}")
        print("\nCopy it from the shared credentials/ folder at repo root:")
        print(r'  copy "..\..\..\..\credentials\credentials.json" scripts\credentials.json')
        sys.exit(1)

    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)

    if creds and creds.valid:
        logger.info("Token is already valid. No action needed.")
        _verify_access(creds, config)
        return

    if creds and creds.expired and creds.refresh_token:
        logger.info("Refreshing expired token...")
        creds.refresh(Request())
    else:
        # Detect WSL2: localhost callback won't be reachable from Windows browser,
        # so skip run_local_server and use the manual copy-paste flow directly.
        import platform
        import pathlib
        is_wsl = "microsoft" in platform.uname().release.lower() or pathlib.Path("/proc/sys/fs/binfmt_misc/WSLInterop").exists()

        flow = InstalledAppFlow.from_client_secrets_file(creds_path, SCOPES)
        if is_wsl:
            # Google deprecated the OOB flow. Use localhost redirect instead:
            # browser redirects to http://localhost/?code=... (which fails to load —
            # that's fine). User copies the full URL from the address bar and pastes it.
            flow.redirect_uri = "http://localhost"
            auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
            print("\n⚠️  WSL2 detected — using manual auth flow.")
            print("   Open this URL in your Windows browser:\n")
            print(f"   {auth_url}\n")
            print("   After approving, your browser will try to load http://localhost/?code=...")
            print("   Copy the FULL URL from your browser's address bar and paste it below.")
            redirect_url = input("   Full redirect URL: ").strip()
            os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # localhost redirect is HTTP
            flow.fetch_token(authorization_response=redirect_url)
            creds = flow.credentials
        else:
            logger.info("Opening browser for OAuth2 consent...")
            creds = flow.run_local_server(port=0, prompt="consent")

    with open(token_path, "w") as f:
        f.write(creds.to_json())
    logger.info("Token saved to: %s", token_path)

    _verify_access(creds, config)

def _verify_access(creds: Credentials, config: dict):
    """Quick sanity check — verify Gmail access and label."""
    print("\n── Verifying Gmail access ──")
    try:
        gmail = build("gmail", "v1", credentials=creds)
        profile = gmail.users().getProfile(userId="me").execute()
        print(f"  ✅ Gmail account: {profile.get('emailAddress')}")

        source_label = config["gmail"]["source_label"]
        labels = gmail.users().labels().list(userId="me").execute().get("labels", [])
        found = [l["name"] for l in labels if source_label.lower() in l["name"].lower()]
        if found:
            print(f"  ✅ Gmail label found: {found}")
        else:
            print(f"  ⚠️  Label '{source_label}' not found — create it in Gmail before running the pipeline")
    except Exception as exc:
        print(f"  ❌ Gmail check failed: {exc}")

    print("\n✅ Setup complete. Run the pipeline with:\n   python scripts\\run_ap_checker.py\n")

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
