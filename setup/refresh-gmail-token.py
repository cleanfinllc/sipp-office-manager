#!/usr/bin/env python3
"""
refresh-gmail-token.py — Re-mint any agent's Gmail OAuth token, WSL2-safe.

`om` and `ap` have their own setup-auth.py. The remaining purposes (`ar`,
`cash`, `invoicing`) only ever minted their token as a side effect of
core/providers/mail/gmail_compat.py calling flow.run_local_server(), which needs a
browser that can reach a localhost listener inside WSL — the same thing the
om/ap scripts deliberately work around. This gives all five purposes one
consistent, non-interactive-safe entry point.

Scopes per purpose match what each consumer asks for, so a token minted here
satisfies Credentials.from_authorized_user_file(path, SCOPES) in the consumer:
    om, ap            -> Gmail + Drive   (Drive folders/PDFs are pre-existing)
    ar, cash, invoicing -> Gmail only

Usage:
    python3 setup/refresh-gmail-token.py --purpose ar
    python3 setup/refresh-gmail-token.py --purpose ar --check-only
    python3 setup/refresh-gmail-token.py --check-all
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.google_delegation import is_delegation_enabled
from core.google_oauth import DRIVE, GMAIL, run_consent_flow

# Purpose -> required scopes. Keep in sync with each consumer's SCOPES list.
PURPOSE_SCOPES = {
    "om":            [GMAIL, DRIVE],
    "ap":            [GMAIL, DRIVE],
    "ar":            [GMAIL],
    "cash":          [GMAIL],
    "invoicing":     [GMAIL],
    "file-renamer":  [GMAIL],
}

CREDS_DIR = REPO_ROOT / "credentials"


def token_path(purpose: str) -> pathlib.Path:
    """Must match core.providers.mail.factory.mail_token_path_for's naming.

    (It used to name gmail_compat.get_email_client, deleted in W9.5 — so the
    contract this mints tokens against pointed at nothing.)
    """
    return CREDS_DIR / f"token-{purpose}.json"


def _account_hint() -> str:
    from core.config_loader import get_config
    company = get_config("company-profile")
    return company.get("gmail", {}).get("from_email", company.get("admin_email", ""))


def check(purpose: str, quiet: bool = False) -> bool:
    """True if the token exists, has the required scopes, and is usable.

    Writes the token file back ONLY when a silent refresh succeeds — that is the
    whole point of a refresh. A revoked token is never written to.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    path = token_path(purpose)
    want = set(PURPOSE_SCOPES[purpose])

    def say(msg: str) -> None:
        if not quiet:
            print(msg)

    if not path.exists():
        say(f"  [X] {purpose:9} missing: {path.name}")
        return False

    # Read GRANTED scopes from the file — passing scopes to
    # from_authorized_user_file echoes the requested set back into creds.scopes,
    # so it cannot tell us what was actually consented to.
    granted = set(json.loads(path.read_text()).get("scopes") or [])
    if not want.issubset(granted):
        say(f"  [X] {purpose:9} missing scope(s): {sorted(want - granted)}")
        return False

    creds = Credentials.from_authorized_user_file(str(path), sorted(want))
    if creds and creds.valid:
        say(f"  [OK] {purpose:9} valid until {creds.expiry}")
        return True
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            path.write_text(creds.to_json())
            say(f"  [OK] {purpose:9} refreshed, valid until {creds.expiry}")
            return True
        except Exception as exc:
            say(f"  [X] {purpose:9} refresh rejected: {str(exc)[:70]}")
            return False
    say(f"  [X] {purpose:9} unusable (no refresh token)")
    return False


def mint(purpose: str) -> None:
    """Run the consent flow and write a fresh token for `purpose`."""
    scopes = PURPOSE_SCOPES[purpose]
    creds_file = CREDS_DIR / "credentials.json"
    if not creds_file.exists():
        print(f"\n[X] OAuth client not found at: {creds_file}")
        sys.exit(1)

    out = token_path(purpose)
    print(f"\nRe-minting {out.name}")
    print(f"  scopes: {', '.join(scopes)}")
    hint = _account_hint()
    if hint:
        print(f"  sign in as: {hint}")

    creds = run_consent_flow(creds_file, scopes, account_hint=hint,
                             token_name=out.name)
    out.write_text(creds.to_json())
    print(f"\n[OK] Token saved to: {out}")
    _verify(creds, scopes)


def _verify(creds, scopes: list[str]) -> None:
    from googleapiclient.discovery import build

    print("\n-- Verifying access --")
    try:
        gmail = build("gmail", "v1", credentials=creds, cache_discovery=False)
        profile = gmail.users().getProfile(userId="me").execute()
        print(f"  [OK] Gmail account: {profile.get('emailAddress')}")
    except Exception as exc:
        print(f"  [X] Gmail check failed: {exc}")

    if DRIVE in scopes:
        try:
            drive = build("drive", "v3", credentials=creds, cache_discovery=False)
            about = drive.about().get(fields="user(emailAddress)").execute()
            print(f"  [OK] Drive access: {about.get('user', {}).get('emailAddress')}")
        except Exception as exc:
            print(f"  [X] Drive check failed: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-mint an agent Gmail OAuth token")
    parser.add_argument("--purpose", choices=sorted(PURPOSE_SCOPES),
                        help="Which token to re-mint (token-<purpose>.json)")
    parser.add_argument("--check-only", action="store_true",
                        help="Exit 0 if the token is valid; never runs consent")
    parser.add_argument("--check-all", action="store_true",
                        help="Report status of every purpose; exit 1 if any is unusable")
    args = parser.parse_args()

    # Under domain-wide delegation no agent reads a token file, so reporting
    # them as "missing — needs re-consent" would send the operator off to mint
    # six credentials that nothing would ever load.
    if is_delegation_enabled() and (args.check_all or args.check_only):
        print("Gmail auth mode: service_account (domain-wide delegation).")
        print("OAuth token files are not used in this mode — nothing to check here.")
        print("Verify Gmail with:  python3 setup/check-gmail-delegation.py")
        sys.exit(0)

    if is_delegation_enabled() and args.purpose:
        print("[!] Delegation is active — agents will not read this token.")
        print("    Minting it only prepares a rollback to gmail_auth=oauth.\n")

    if args.check_all:
        print("Gmail token status:")
        results = {p: check(p) for p in sorted(PURPOSE_SCOPES)}
        bad = [p for p, ok in results.items() if not ok]
        if bad:
            print(f"\nNeeds re-consent: {', '.join(bad)}")
            print("Run:  " + "  ".join(
                f"python3 setup/refresh-gmail-token.py --purpose {p}" for p in bad))
            sys.exit(1)
        print("\nAll tokens valid.")
        sys.exit(0)

    if not args.purpose:
        parser.error("--purpose is required unless --check-all is given")

    if args.check_only:
        sys.exit(0 if check(args.purpose) else 1)

    try:
        mint(args.purpose)
    except RuntimeError as exc:
        # No TTY / no browser — a traceback here just buries the instruction.
        print(f"\n[X] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
