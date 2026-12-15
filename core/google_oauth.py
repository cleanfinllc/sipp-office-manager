"""Shared Google OAuth consent flow — WSL2-safe and headless-safe.

Every agent that talks to Gmail/Drive eventually needs to mint a token. Doing
that with ``flow.run_local_server()`` breaks in two environments this project
actually runs in:

* **WSL2** — the consent browser lives on Windows and cannot reliably reach a
  localhost listener inside the WSL VM, so the callback never arrives.
* **Containers / schedulers** — there is no browser and no attached stdin, so
  ``run_local_server()`` blocks until the run is killed. A dashboard-launched
  run would stream nothing and hang instead of failing with a usable message.

``run_consent_flow`` picks the right strategy for the current environment and
refuses to prompt when nobody can answer.
"""
from __future__ import annotations

import os
import pathlib
import platform
import sys

GMAIL = "https://mail.google.com/"
DRIVE = "https://www.googleapis.com/auth/drive"


def is_wsl() -> bool:
    """True when running under WSL (localhost callbacks are unreliable)."""
    return (
        "microsoft" in platform.uname().release.lower()
        or pathlib.Path("/proc/sys/fs/binfmt_misc/WSLInterop").exists()
    )


def is_headless() -> bool:
    """True when no human can complete an interactive consent flow.

    Cloud Run and Kubernetes set their own markers; everything else is judged by
    whether stdin is a terminal, which is what actually matters for the manual
    paste flow. A dashboard- or scheduler-spawned subprocess gets a pipe, not a
    TTY, so it lands here.
    """
    if os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN") or os.environ.get("CLOUD_PLATFORM"):
        return True
    try:
        return not sys.stdin.isatty()
    except (AttributeError, ValueError):
        return True


def consent_hint(token_name: str) -> str:
    """The command a human should run to fix a missing/revoked token."""
    purpose = token_name.removeprefix("token-").removesuffix(".json")
    return f"python3 setup/refresh-gmail-token.py --purpose {purpose}"


def run_consent_flow(credentials_path, scopes, account_hint: str = "",
                     token_name: str = ""):
    """Run the OAuth consent flow and return fresh Credentials.

    Args:
        credentials_path: Path to the OAuth client secrets (credentials.json).
        scopes: Scopes to request.
        account_hint: Email pre-filled on the consent screen.
        token_name: Token file name, used only for error messages.

    Raises:
        RuntimeError: If the environment cannot complete an interactive flow.
        FileNotFoundError: If the OAuth client file is missing.
    """
    from google_auth_oauthlib.flow import InstalledAppFlow

    credentials_path = pathlib.Path(credentials_path)
    if not credentials_path.exists():
        raise FileNotFoundError(f"OAuth client not found at {credentials_path}")

    if is_headless():
        raise RuntimeError(
            f"Cannot run OAuth consent without a terminal or browser "
            f"({token_name or 'token'} is missing or revoked). "
            f"Run this on the host, then re-launch: {consent_hint(token_name)}"
        )

    scopes = list(scopes)
    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), scopes)

    if is_wsl():
        # Google deprecated the OOB flow, so use a localhost redirect: the
        # browser lands on http://localhost/?code=... (which fails to load —
        # expected) and the user pastes that full URL back here.
        flow.redirect_uri = "http://localhost"
        auth_url, _ = flow.authorization_url(
            prompt="consent", access_type="offline",
            **({"login_hint": account_hint} if account_hint else {}),
        )
        print("\n[!] WSL2 detected — manual auth flow.")
        print("    Open this URL in your Windows browser:\n")
        print(f"    {auth_url}\n")
        if account_hint:
            print(f"    Sign in as: {account_hint}")
        print("    After approving, the browser will fail to load http://localhost/?code=...")
        print("    Copy the FULL URL from the address bar and paste it below.")
        redirect_url = input("    Full redirect URL: ").strip()
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # localhost redirect is HTTP
        flow.fetch_token(authorization_response=redirect_url)
        return flow.credentials

    print("\nOpening browser for OAuth2 consent...")
    return flow.run_local_server(
        port=0, login_hint=account_hint, access_type="offline", prompt="consent"
    )
