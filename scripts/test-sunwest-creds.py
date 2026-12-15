"""
scripts/test-sunwest-creds.py — Diagnose SunWest credential mismatch between
local environment and GCP Secret Manager.

Reads local sunwest-creds.json + SUNWEST_MASTER_PWD, reads the same from
Secret Manager, compares them byte-for-byte, and attempts decryption with
every combination so you know exactly what is wrong and where.

Usage:
    python scripts/test-sunwest-creds.py

Requirements:
    pip install google-cloud-secret-manager cryptography
    gcloud auth application-default login   (already set up)
"""

import base64
import hashlib
import json
import os
import sys
from pathlib import Path

PROJECT_ID      = "your-gcp-project-id"
SECRET_CREDS    = "sunwest-creds"
SECRET_PWD      = "sunwest-master-pwd"
REPO_ROOT       = Path(__file__).parent.parent
LOCAL_CREDS     = REPO_ROOT / "credentials" / "encrypted" / "sunwest-creds.json"

PASS = "  \033[32m✓ PASS\033[0m"
FAIL = "  \033[31m✗ FAIL\033[0m"
WARN = "  \033[33m⚠ WARN\033[0m"

def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:20]

def try_decrypt(creds_bytes: bytes, password: str, label: str):
    try:
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes
        payload = json.loads(creds_bytes)
        salt    = base64.b64decode(payload["salt"])
        token   = payload["token"].encode()
        kdf     = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=480_000)
        key     = base64.urlsafe_b64encode(kdf.derive(password.encode()))
        result  = json.loads(Fernet(key).decrypt(token).decode())
        print(f"{PASS}  Decryption [{label}]: company={result['company_id']}  user={result['user_id']}  pin={'*'*len(result.get('pin') or result.get('password') or '')}")
        return True
    except Exception as e:
        print(f"{FAIL}  Decryption [{label}]: {e}")
        return False

def main():
    print()
    print("=" * 64)
    print("  SunWest Credential Diagnostic")
    print("=" * 64)

    # ── Import Secret Manager ─────────────────────────────────────────
    try:
        from google.cloud import secretmanager
    except ImportError:
        print("ERROR: run: pip install google-cloud-secret-manager")
        sys.exit(1)

    sm = secretmanager.SecretManagerServiceClient()

    def read_secret(name: str) -> bytes | None:
        try:
            resp = sm.access_secret_version(
                name=f"projects/{PROJECT_ID}/secrets/{name}/versions/latest"
            )
            return resp.payload.data
        except Exception as e:
            print(f"{FAIL}  Cannot read secret '{name}': {e}")
            return None

    # ══════════════════════════════════════════════════════════════════
    # 1. Credentials file
    # ══════════════════════════════════════════════════════════════════
    print("\n── 1. sunwest-creds.json ────────────────────────────────────")

    local_creds = LOCAL_CREDS.read_bytes() if LOCAL_CREDS.exists() else None
    if local_creds:
        print(f"  Local  : {len(local_creds)} bytes  sha256={sha(local_creds)}")
    else:
        print(f"{FAIL}  Local  : not found at {LOCAL_CREDS}")

    sm_creds = read_secret(SECRET_CREDS)
    if sm_creds:
        print(f"  Secret : {len(sm_creds)} bytes  sha256={sha(sm_creds)}")
        trailing = [hex(b) for b in sm_creds[-4:]]
        print(f"           last 4 bytes: {trailing}")

    if local_creds and sm_creds:
        if local_creds.rstrip() == sm_creds.rstrip():
            print(f"{PASS}  Content matches (ignoring trailing whitespace)")
        else:
            print(f"{FAIL}  Content DOES NOT match")
            # Show first differing byte
            for i, (a, b) in enumerate(zip(local_creds, sm_creds)):
                if a != b:
                    print(f"           First diff at byte {i}: local={hex(a)} secret={hex(b)}")
                    break
            if len(local_creds) != len(sm_creds):
                print(f"           Length: local={len(local_creds)}  secret={len(sm_creds)}")

    # ══════════════════════════════════════════════════════════════════
    # 2. Master password
    # ══════════════════════════════════════════════════════════════════
    print("\n── 2. SUNWEST_MASTER_PWD ────────────────────────────────────")

    local_pwd_raw = os.environ.get("SUNWEST_MASTER_PWD", "")
    if local_pwd_raw:
        local_pwd = local_pwd_raw.strip()
        extra = len(local_pwd_raw) - len(local_pwd)
        print(f"  Local  : {len(local_pwd)} chars  sha256={sha(local_pwd.encode())}")
        if extra:
            print(f"{WARN}  Local has {extra} trailing whitespace char(s) — strip() fixes this")
        else:
            print(f"{PASS}  Local has no trailing whitespace")
    else:
        local_pwd = ""
        print(f"{WARN}  Local  : SUNWEST_MASTER_PWD not set in environment")

    sm_pwd_raw = read_secret(SECRET_PWD)
    if sm_pwd_raw:
        sm_pwd = sm_pwd_raw.decode("utf-8", errors="replace").strip()
        extra = len(sm_pwd_raw) - len(sm_pwd.encode())
        print(f"  Secret : {len(sm_pwd)} chars  sha256={sha(sm_pwd.encode())}")
        trailing_bytes = [hex(b) for b in sm_pwd_raw[-4:]]
        print(f"           last 4 bytes: {trailing_bytes}")
        if extra:
            print(f"{FAIL}  Secret has {extra} trailing byte(s) that strip() removes: {trailing_bytes}")
        else:
            print(f"{PASS}  Secret has no trailing bytes")
    else:
        sm_pwd = ""

    if local_pwd and sm_pwd:
        if local_pwd == sm_pwd:
            print(f"{PASS}  Passwords match")
        else:
            print(f"{FAIL}  Passwords DO NOT match")
            print(f"           local  sha256={sha(local_pwd.encode())}")
            print(f"           secret sha256={sha(sm_pwd.encode())}")

    # ══════════════════════════════════════════════════════════════════
    # 3. Decryption matrix — try every combination
    # ══════════════════════════════════════════════════════════════════
    print("\n── 3. Decryption matrix ─────────────────────────────────────")
    print("  Testing all combinations of (creds source) × (password source)")
    print()

    combos = []
    if local_creds and local_pwd:
        combos.append((local_creds, local_pwd, "local-creds  + local-pwd "))
    if local_creds and sm_pwd:
        combos.append((local_creds, sm_pwd,    "local-creds  + secret-pwd"))
    if sm_creds and local_pwd:
        combos.append((sm_creds,    local_pwd, "secret-creds + local-pwd "))
    if sm_creds and sm_pwd:
        combos.append((sm_creds,    sm_pwd,    "secret-creds + secret-pwd"))  # ← what Cloud Run uses

    any_pass = False
    for creds, pwd, label in combos:
        ok = try_decrypt(creds, pwd, label)
        any_pass = any_pass or ok

    # ══════════════════════════════════════════════════════════════════
    # 4. Verdict
    # ══════════════════════════════════════════════════════════════════
    print("\n── 4. Verdict ───────────────────────────────────────────────")

    cr_ok = sm_creds is not None and sm_pwd != ""
    if cr_ok:
        cloud_ok = try_decrypt(sm_creds, sm_pwd, "CLOUD RUN simulation")
        if cloud_ok:
            print(f"{PASS}  Cloud Run WILL decrypt successfully — issue is elsewhere")
        else:
            print(f"{FAIL}  Cloud Run WILL FAIL — secret-creds + secret-pwd cannot decrypt")
            print()
            print("  Fix options:")
            if local_creds and try_decrypt(local_creds, local_pwd, "local"):
                print("  → Local creds+pwd work. Re-upload both secrets:")
                print("    python scripts/test-sunwest-creds.py  (run this first)")
                print("    python deploy.py --stack your-tenant --cloud gcp --action secrets")
            else:
                print("  → Re-encrypt from scratch:")
                print("    python modules/cash-management/scripts/encrypt-sunwest-creds.py")
                print("    python deploy.py --stack your-tenant --cloud gcp --action secrets")

    print()
    print("=" * 64)
    print()

if __name__ == "__main__":
    main()
