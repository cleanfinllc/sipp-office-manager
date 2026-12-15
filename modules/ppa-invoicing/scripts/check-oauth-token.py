#!/usr/bin/env python3
"""
check-oauth-token.py
--------------------
Pre-flight OAuth2 token validator for unattended (scheduled) runs.

Attempts a silent token refresh using the cached refresh token.
Exits 0 if the token is valid (or was successfully refreshed), or if this
  deployment does not use OAuth tokens at all (see below).
Exits 1 if the token is missing, revoked, or cannot be refreshed
  — in that case a manual interactive run is required first.

Called before launching the pipeline so a headless scheduler run never hangs
waiting for a browser.

Two bugs fixed 2026-08-12 (W11 review follow-up), both of which made this
report FAIL on a perfectly healthy deployment:

  * ``sys.path`` was pointed at ``modules/`` rather than the repo root, so the
    very first import raised ``ModuleNotFoundError: No module named 'core'``
    and the preflight never ran at all.
  * **A missing token file is not a failure under domain-wide delegation.**
    With ``tenant.json -> gmail_auth: "service_account"`` there are no token
    files by design, and this script's whole premise — "no token means a human
    must complete a browser flow" — does not apply. It is the same
    misdiagnosis that made W11 record the Gmail live suite as unrunnable
    because ``credentials/token-om.json`` was absent.

NOTE: its only caller USED to be ``modules/ppa-invoicing/run-scheduled.bat``,
which invoked ``scripts\\check_oauth_token.py`` — an underscored name that does
not exist (this file is hyphenated) — and which the 2026-07-25 Linux-only
migration had already orphaned. All nine ``.bat`` files were retired on
2026-08-12. Nothing calls this script automatically now; it remains as a
manual preflight (``python modules/ppa-invoicing/scripts/check-oauth-token.py``)
and as the place the delegation-vs-OAuth distinction is written down.
"""

import sys
from pathlib import Path

# -- Company config -----------------------------------------------------------
# Repo root is FOUR levels up (scripts -> ppa-invoicing -> modules -> root),
# the same walk CREDS_DIR below already did correctly.
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.config_loader import get_config
_company     = get_config("company-profile")
GMAIL_ACCOUNT = _company.get("gmail", {}).get("from_email", _company.get("admin_email", ""))

CREDS_DIR    = _REPO_ROOT / "credentials"
TOKEN_FILE   = CREDS_DIR / "token-invoicing.json"
SCOPES       = ["https://mail.google.com/"]

def main():
    # ── Delegation uses no tokens at all ──────────────────────────────────────
    try:
        from core.google_delegation import is_delegation_enabled
        delegated = is_delegation_enabled()
    except Exception:
        delegated = False
    if delegated:
        print(
            "OAUTH_PREFLIGHT: OK — this deployment uses domain-wide delegation "
            "(tenant.json gmail_auth=service_account), which uses no OAuth token "
            "files. There is nothing to refresh and no browser flow to complete."
        )
        sys.exit(0)

    # ── Check token file exists ───────────────────────────────────────────────
    if not TOKEN_FILE.exists():
        print(
            f"OAUTH_PREFLIGHT: FAIL — {TOKEN_FILE.name} not found.\n"
            "Re-mint it with:\n"
            "  python setup/refresh-gmail-token.py --purpose invoicing\n"
            f"A browser window will open to authorize {GMAIL_ACCOUNT}."
        )
        sys.exit(1)

    # ── Load credentials ──────────────────────────────────────────────────────
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
    except ImportError:
        print(
            "OAUTH_PREFLIGHT: FAIL — google-auth not installed.\n"
            "Run: pip install google-auth google-auth-oauthlib google-auth-httplib2"
        )
        sys.exit(1)

    try:
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    except Exception as e:
        print(f"OAUTH_PREFLIGHT: FAIL — could not load token file: {e}")
        sys.exit(1)

    # ── Already valid ─────────────────────────────────────────────────────────
    if creds.valid:
        print("OAUTH_PREFLIGHT: OK — token is valid, no refresh needed.")
        sys.exit(0)

    # ── Needs refresh ─────────────────────────────────────────────────────────
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
            print("OAUTH_PREFLIGHT: OK — token was expired, refreshed successfully.")
            sys.exit(0)
        except Exception as e:
            print(
                f"OAUTH_PREFLIGHT: FAIL — token refresh failed: {e}\n"
                "The refresh token may have been revoked or has expired (>6 months unused).\n"
                "Re-mint it with:\n"
                "  python setup/refresh-gmail-token.py --purpose invoicing"
            )
            sys.exit(1)

    # ── No refresh token ──────────────────────────────────────────────────────
    print(
        "OAUTH_PREFLIGHT: FAIL — token has no refresh_token; manual re-auth required.\n"
        "Re-mint it with:\n"
        "  python setup/refresh-gmail-token.py --purpose invoicing"
    )
    sys.exit(1)

if __name__ == "__main__":
    main()
