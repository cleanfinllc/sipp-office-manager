"""
setup_qbo_auth.py — One-time OAuth 2.0 setup for QuickBooks Online API.

Run this once to authorise access and save your refresh token.
After that, 2_scan_qbo.py handles token refresh automatically on every run.

Usage:
    python scripts\\setup_qbo_auth.py

What it does:
  1. Asks for your Client ID, Client Secret, and Realm ID
  2. Opens your browser to the Intuit OAuth consent screen
  3. After you approve, Intuit redirects to your registered redirect URI — copy that full URL
  4. Paste the URL back into the terminal
  5. Exchanges the auth code for access + refresh tokens
  6. Saves everything to qbo-creds.json (never commit this file)

Where to find your credentials:
  - Client ID / Secret  : developer.intuit.com → Dashboard → your app → Keys & credentials
  - Realm ID            : Log into QBO → look at the URL: .../app/homepage?... realmId=XXXXXXXXX
                          Or: the number after /company/ in any QBO URL

Redirect URI is loaded from config/company-profile.json → qbo.redirect_uri.
"""

import base64
import json
import os
import secrets
import sys
import urllib.parse
import urllib.request
from pathlib import Path

SCRIPT_DIR  = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
CREDS_PATH  = SCRIPT_DIR.parent.parent.parent / "credentials" / "qbo-creds.json"  # canonical (2026-06-12)

# Load company profile for branding and QBO redirect URI
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import get_config
from core.browser import open_url
from core.qbo_creds import save_creds
_company = get_config("company-profile")
COMPANY_NAME = _company.get("company_short", _company.get("company_name", "Office Manager"))
REDIRECT  = _company.get("qbo", {}).get("redirect_uri", "https://localhost")

AUTH_BASE = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
SCOPE     = "com.intuit.quickbooks.accounting"

# ---------------------------------------------------------------------------
# OAuth helpers
# ---------------------------------------------------------------------------

def _build_auth_url(client_id: str, state: str) -> str:
    params = {
        "client_id":     client_id,
        "response_type": "code",
        "scope":         SCOPE,
        "redirect_uri":  REDIRECT,
        "state":         state,
    }
    return AUTH_BASE + "?" + urllib.parse.urlencode(params)

def _exchange_code(code: str, client_id: str, client_secret: str) -> dict:
    """Exchange authorization code for tokens."""
    credentials = base64.b64encode(
        f"{client_id}:{client_secret}".encode()
    ).decode()

    data = urllib.parse.urlencode({
        "grant_type":   "authorization_code",
        "code":         code,
        "redirect_uri": REDIRECT,
    }).encode()

    req = urllib.request.Request(
        TOKEN_URL,
        data=data,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type":  "application/x-www-form-urlencoded",
            "Accept":        "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())

def _verify_connection(access_token: str, realm_id: str) -> str:
    """Call company-info to verify the connection works."""
    url = (
        f"https://quickbooks.api.intuit.com/v3/company/{realm_id}"
        f"/companyinfo/{realm_id}?minorversion=65"
    )
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept":        "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
            return data.get("CompanyInfo", {}).get("CompanyName", "Unknown")
    except Exception as e:
        return f"(could not verify: {e})"

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("\n" + "=" * 56)
    print(f"  {COMPANY_NAME} — QuickBooks Online OAuth Setup")
    print("=" * 56)
    print()
    print("Redirect URI registered in your Intuit app:")
    print(f"    {REDIRECT}")
    print()

    # Load existing creds as defaults
    existing = {}
    if CREDS_PATH.exists():
        try:
            existing = json.loads(CREDS_PATH.read_text())
            print("(Existing qbo-creds.json found — press Enter to keep values)\n")
        except Exception:
            pass

    def prompt(label, key, secret=False):
        default = existing.get(key, "")
        display_default = ("***set***" if default and secret else default)
        hint = f" [{display_default}]" if display_default else ""
        value = input(f"{label}{hint}: ").strip()
        if not value and default:
            return default
        if not value:
            print(f"  {label} is required.")
            sys.exit(1)
        return value

    client_id     = prompt("Client ID",     "client_id")
    client_secret = prompt("Client Secret", "client_secret", secret=True)
    realm_id      = prompt("Realm ID",      "realm_id")

    # State token for CSRF protection
    state = secrets.token_urlsafe(16)

    # Open browser for Intuit authorization
    auth_url = _build_auth_url(client_id, state)
    print("\nOpening browser for Intuit authorization...")
    print(f"If the browser doesn't open, go to:\n  {auth_url}\n")
    open_url(auth_url)

    print("After approving access, Intuit will redirect your browser to")
    print(f"  {REDIRECT}?code=...&state=...&realmId=...")
    print()
    print(f"The page may show a 404 or the {COMPANY_NAME} website — that's fine.")
    print("Copy the FULL URL from your browser's address bar and paste it below.")
    print()

    pasted_url = input("Paste the full redirect URL here:\n> ").strip()
    if not pasted_url:
        print("\nERROR: No URL provided.")
        sys.exit(1)

    parsed   = urllib.parse.urlparse(pasted_url)
    params   = dict(urllib.parse.parse_qsl(parsed.query))

    if "error" in params:
        print(f"\nERROR from Intuit: {params}")
        sys.exit(1)

    if params.get("state") != state:
        print("\nERROR: State mismatch — possible CSRF attempt, or wrong URL pasted. Aborting.")
        print(f"  Expected state: {state}")
        print(f"  Got state:      {params.get('state')}")
        sys.exit(1)

    code = params.get("code")
    if not code:
        print("\nERROR: No 'code' parameter found in the URL.")
        print(f"  Parsed params: {params}")
        sys.exit(1)

    print("Exchanging authorization code for tokens...")
    try:
        tokens = _exchange_code(code, client_id, client_secret)
    except Exception as e:
        print(f"\nERROR exchanging code: {e}")
        sys.exit(1)

    access_token  = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    expires_in    = tokens.get("expires_in", 3600)

    if not access_token or not refresh_token:
        print(f"\nERROR: Unexpected token response: {tokens}")
        sys.exit(1)

    # Verify connection
    print("Verifying connection...")
    company_name = _verify_connection(access_token, realm_id)
    print(f"Connected to: {company_name}")

    # Save credentials
    creds = {
        "_note": "QBO OAuth credentials — never commit this file to git",
        "client_id":     client_id,
        "client_secret": client_secret,
        "realm_id":      realm_id,
        "refresh_token": refresh_token,
        "access_token":  access_token,
        "company_name":  company_name,
    }
    save_creds(creds, CREDS_PATH)
    os.chmod(str(CREDS_PATH), 0o600)  # owner read/write only

    print(f"\nCredentials saved to: {CREDS_PATH}")
    print()
    print("Setup complete. You can now run:")
    print("    python scripts\\2_scan_qbo.py")
    print()

if __name__ == "__main__":
    main()
