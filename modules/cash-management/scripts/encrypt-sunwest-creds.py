"""
Encrypt SunWest login credentials (run again whenever they change).

Prompts for your SunWest Company ID, User ID and PIN (what the login page
asks for after the User ID — NOT the account password, which it never asks), then encrypts them
with a master password you choose. The encrypted file is safe to keep on disk —
useless without the master password.

  credentials/encrypted/sunwest-creds.json   (salt + Fernet token, PBKDF2 480k)

Usage:
  python3 modules/cash-management/scripts/encrypt-sunwest-creds.py

Re-run this after a SunWest PIN CHANGE. Keep the SAME master password: it
is what fetch-sunwest-balances.py uses to decrypt, and it is already set as
SUNWEST_MASTER_PWD in .env.local. Changing it means updating .env.local too.

The master password is read at run time from SUNWEST_MASTER_PWD, or prompted on
a TTY. To set it for a shell session (bash / WSL):

  export SUNWEST_MASTER_PWD='your-master-password'

Persist it by editing .env.local (gitignored) rather than exporting each time;
scripts/local-deploy.sh and the agents already source it from there.

SunWest's emailed verification code (added 2026-11) is deliberately NOT stored
here — it is single-use. The login reads it from the mailbox; see
core/bank_otp.py and bank-config.json -> banks.bank_1.otp_email.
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
    print("ERROR: cryptography not installed. Run:  pip install cryptography")
    sys.exit(1)

BASE_DIR   = Path(__file__).parent.parent
CREDS_FILE = BASE_DIR.parent.parent / "credentials" / "encrypted" / "sunwest-creds.json"

def derive_key(master_pwd: str, salt: bytes) -> bytes:
    """Derive a Fernet key from master password + salt using PBKDF2."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=480_000,
    )
    return base64.urlsafe_b64encode(kdf.derive(master_pwd.encode()))

def main():
    print()
    print("╔══════════════════════════════════════════════════════════╗")
    print("║   SunWest Credential Encryption — One-Time Setup        ║")
    print("╚══════════════════════════════════════════════════════════╝")
    print()
    print("  Your credentials will be AES-encrypted before saving.")
    print("  The master password is never stored — only you know it.")
    print()

    company_id = input("  SunWest Company ID : ").strip()
    user_id    = input("  SunWest User ID    : ").strip()
    # SunWest's login asks for the PIN, never the account password (operator,
    # 2026-12-02); the two differ, so only the PIN is stored.
    pin = getpass.getpass("  SunWest PIN        : ")
    # Typed blind, so confirm it: on 2026-12-02 a 16-character secret was
    # stored as 6 and every login then stalled silently on SunWest's PIN page.
    if getpass.getpass("  Confirm PIN        : ") != pin:
        print("\n  ERROR: The two PINs differ — nothing was saved.")
        sys.exit(1)

    if not company_id or not user_id or not pin:
        print("\n  ERROR: Company ID, User ID and PIN are all required.")
        sys.exit(1)
    print(f"  PIN length         : {len(pin)} characters")

    print()
    print("  Now choose a master password to encrypt these credentials.")
    print("  You'll need this master password every time the pipeline runs.")
    print("  Set it as the env var SUNWEST_MASTER_PWD to avoid being prompted.")
    print()
    master_pwd = getpass.getpass("  Master password        : ")
    master_chk = getpass.getpass("  Confirm master password: ")

    if master_pwd != master_chk:
        print("\n  ERROR: Master passwords do not match.")
        sys.exit(1)
    if len(master_pwd) < 8:
        print("\n  WARNING: Master password is very short — consider using a longer one.")

    # Encrypt
    salt  = os.urandom(16)
    key   = derive_key(master_pwd, salt)
    f     = Fernet(key)
    creds = json.dumps({
        "company_id": company_id,
        "user_id":    user_id,
        "pin":        pin,
    }).encode()
    token = f.encrypt(creds)

    payload = {
        "_note": "Encrypted SunWest credentials. Do not edit. Re-run modules/cash-management/scripts/encrypt-sunwest-creds.py to update.",
        "salt":  base64.b64encode(salt).decode(),
        "token": token.decode(),
    }

    with open(CREDS_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)

    print()
    print(f"  ✓ Credentials encrypted and saved to: {CREDS_FILE.name}")
    print()
    print("  Next steps:")
    print("  1. Keep SUNWEST_MASTER_PWD in .env.local (gitignored) set to this master")
    print("     password — the agents read it from there.")
    print("  2. The emailed login verification code is NOT stored here: it changes every")
    print("     login. The login reads it from the mailbox (bank-config.json ->")
    print("     banks.bank_1.otp_email). See core/bank_otp.py.")
    print()

if __name__ == "__main__":
    main()
