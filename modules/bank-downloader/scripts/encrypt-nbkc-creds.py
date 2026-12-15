"""
encrypt_nbkc_creds.py  —  One-time setup: encrypt NBKC login credentials.

Stores encrypted login_id + password in nbkc-creds.json alongside the other
bank credential files.

Run once:
    python scripts\\encrypt_nbkc_creds.py

The master password you choose here must be entered each time
download_statements.py runs for NBKC (or set NBKC_MASTER_PWD env var).
"""

import base64
import getpass
import json
import os
import sys
from pathlib import Path

try:
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes
except ImportError:
    print("ERROR: cryptography not installed.")
    print("  Run: pip install cryptography --break-system-packages")
    sys.exit(1)

# ── Output path — same folder as sunwest-creds.json ───────────────────────────
_SCRIPT_DIR = Path(__file__).resolve().parent
_CREDS_ENC  = _SCRIPT_DIR.parent.parent.parent / "credentials" / "encrypted"
OUTPUT_PATH = _CREDS_ENC / "nbkc-creds.json"

def encrypt_creds(login_id: str, password: str, master: str) -> dict:
    salt = os.urandom(16)
    kdf  = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000
    )
    key     = base64.urlsafe_b64encode(kdf.derive(master.encode()))
    payload = json.dumps({"login_id": login_id, "password": password}).encode()
    token   = Fernet(key).encrypt(payload)
    return {
        "salt":  base64.b64encode(salt).decode(),
        "token": token.decode(),
    }

def main():
    print()
    print("  ════════════════════════════════════════════════════")
    print("   NBKC — Credential Setup")
    print("   Portal: https://nbkc.com")
    print("  ════════════════════════════════════════════════════")
    print()

    login_id = input("  NBKC Login ID: ").strip()
    password = getpass.getpass("  NBKC password: ")
    print()
    print("  Choose a master password to encrypt these credentials.")
    print("  You'll need this each time download_statements.py runs")
    print("  (or set the NBKC_MASTER_PWD environment variable).")
    print()
    master  = getpass.getpass("  Master password        : ")
    confirm = getpass.getpass("  Confirm master password: ")

    if master != confirm:
        print("\n  ERROR: Passwords do not match. Re-run the script.")
        sys.exit(1)

    payload = encrypt_creds(login_id, password, master)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    print()
    print(f"  ✓  Saved: {OUTPUT_PATH}")
    print()
    print("  The downloader reads the master password from the environment.")
    print("  Without it the bank is SKIPPED on any unattended run -- there is no")
    print("  terminal to prompt from when the dashboard launches the agent.")
    print()
    print("  Add this line to .env.local (gitignored) in the repo root:")
    print("    NBKC_MASTER_PWD=your-master-password")
    print()
    print("  Then: bash scripts/local-deploy.sh start")
    print()

if __name__ == "__main__":
    main()
