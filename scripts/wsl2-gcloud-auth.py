#!/usr/bin/env python3
"""
wsl2-gcloud-auth.py — Authenticate gcloud inside WSL2 without a browser.

WSL2 cannot open a browser automatically. This script runs both required
gcloud auth commands with --no-launch-browser, which prints a URL you
copy-paste into any browser and then paste the auth code back here.

Run once whenever gcloud auth expires (typically every ~12 hours for ADC).

Usage:
    python3 scripts/wsl2-gcloud-auth.py          # both gcloud user + ADC
    python3 scripts/wsl2-gcloud-auth.py --adc     # ADC only
    python3 scripts/wsl2-gcloud-auth.py --user    # gcloud user login only
    python3 scripts/wsl2-gcloud-auth.py --check   # verify current state, no auth
"""

from __future__ import annotations

import argparse
import subprocess
import sys


def _run(cmd: list[str]) -> int:
    print(f"\n  $ {' '.join(cmd)}\n")
    r = subprocess.run(cmd)
    return r.returncode


def check_user_auth() -> bool:
    r = subprocess.run(
        ["gcloud", "config", "get-value", "account"],
        capture_output=True, text=True,
    )
    account = r.stdout.strip()
    if account and account != "(unset)":
        print(f"  gcloud user  : OK  ({account})")
        return True
    print("  gcloud user  : EXPIRED / not set")
    return False


def check_adc() -> bool:
    r = subprocess.run(
        ["gcloud", "auth", "application-default", "print-access-token"],
        capture_output=True, text=True,
    )
    if r.returncode == 0 and r.stdout.strip():
        print("  ADC          : OK  (token valid)")
        return True
    reason = r.stderr.strip().splitlines()[0] if r.stderr.strip() else "unknown"
    print(f"  ADC          : EXPIRED  ({reason})")
    return False


def auth_user() -> bool:
    print("\n" + "="*60)
    print("  STEP 1 — gcloud user login (--no-launch-browser)")
    print("="*60)
    print("  Copy the URL printed below into any browser.")
    print("  After approving, paste the verification code here.\n")
    rc = _run(["gcloud", "auth", "login", "--no-launch-browser"])
    if rc != 0:
        print(f"\n  ERROR: gcloud auth login failed (exit {rc})", file=sys.stderr)
        return False
    return True


def auth_adc() -> bool:
    print("\n" + "="*60)
    print("  STEP 2 — Application Default Credentials (--no-launch-browser)")
    print("="*60)
    print("  Copy the URL printed below into any browser.")
    print("  After approving, paste the verification code here.\n")
    rc = _run(["gcloud", "auth", "application-default", "login", "--no-launch-browser"])
    if rc != 0:
        print(f"\n  ERROR: ADC login failed (exit {rc})", file=sys.stderr)
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Authenticate gcloud in WSL2 without a browser",
    )
    parser.add_argument("--adc",   action="store_true", help="ADC only (skip user login)")
    parser.add_argument("--user",  action="store_true", help="User login only (skip ADC)")
    parser.add_argument("--check", action="store_true", help="Check current state only")
    args = parser.parse_args()

    print("\n  SIPP Office Manager — WSL2 gcloud auth\n")

    # ── Check-only mode ───────────────────────────────────────────────────────
    if args.check:
        user_ok = check_user_auth()
        adc_ok  = check_adc()
        if user_ok and adc_ok:
            print("\n  All credentials valid. Ready to run deploy / proxy.\n")
            sys.exit(0)
        else:
            print("\n  Run without --check to re-authenticate.\n")
            sys.exit(1)

    # ── Auth flow ─────────────────────────────────────────────────────────────
    do_user = not args.adc   # run user login unless --adc-only
    do_adc  = not args.user  # run ADC unless --user-only

    if do_user:
        if not auth_user():
            sys.exit(1)

    if do_adc:
        if not auth_adc():
            sys.exit(1)

    # ── Verify ────────────────────────────────────────────────────────────────
    print("\n" + "="*60)
    print("  Verifying credentials ...")
    print("="*60)
    user_ok = check_user_auth()
    adc_ok  = check_adc()

    if user_ok and adc_ok:
        print("\n  All credentials valid.")
        print("  You can now run:")
        print("    python3 scripts/cloud-sql-proxy.py start")
        print("    python3 deploy.py --stack your-tenant --cloud gcp --action up\n")
        sys.exit(0)
    else:
        print("\n  One or more credentials still invalid. Re-run this script.\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
