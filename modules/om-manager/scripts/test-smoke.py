"""
test_smoke.py -- End-to-end smoke test for O&M Manager.

Checks everything that can be verified without actually sending emails or
modifying the live database. Safe to run at any time.

Usage:
  python scripts\\test_smoke.py           # Full smoke test
  python scripts\\test_smoke.py --quick   # Skip Gmail auth check (faster)

Exit code 0 = all checks passed. Non-zero = failures (see output).
"""

import sys
import os
import json
import argparse

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)

from core.config_loader import module_config_path
OM_CONFIG = module_config_path("om-manager", "om-config.json")

PASS = "  [OK]"
FAIL = "  [FAIL]"
WARN = "  [WARN]"

results = []

def check(label, fn):
    """Run fn(); record pass/fail. Returns True on pass."""
    try:
        msg = fn()
        results.append((True, label, msg or ""))
        print(f"{PASS} {label}" + (f"  ({msg})" if msg else ""))
        return True
    except Exception as exc:
        results.append((False, label, str(exc)))
        print(f"{FAIL} {label}")
        print(f"       {exc}")
        return False

# -----------------------------------------------------------------------------
# 1. Config files
# -----------------------------------------------------------------------------

def section(title):
    print(f"\n{'-' * 55}")
    print(f"  {title}")
    print(f"{'-' * 55}")

section("1. Config files")

def chk_om_config():
    path = OM_CONFIG
    with open(path) as f:
        cfg = json.load(f)
    mode = cfg.get("mode", "?")
    n_llcs = len(cfg.get("llcs", {}))
    return f"mode={mode}, {n_llcs} LLCs"

def chk_ae_site_map():
    path = module_config_path("om-manager", "ae-site-map.json")
    with open(path) as f:
        data = json.load(f)
    n = len(data.get("site_to_llc", {}))
    return f"{n} sites mapped"

def chk_vendor_contacts():
    from core.config_loader import module_config_path
    path = module_config_path("om-manager", "vendor-contacts.json")
    with open(path) as f:
        data = json.load(f)
    n = len(data.get("vendors", []))
    return f"{n} vendors"

check("om-config.json loads",        chk_om_config)
check("ae-site-map.json loads",      chk_ae_site_map)
check("vendor-contacts.json loads",  chk_vendor_contacts)

def chk_credentials():
    with open(OM_CONFIG) as f:
        cfg = json.load(f)
    creds = os.path.normpath(os.path.join(PROJECT_ROOT, cfg["email"]["credentials_file"]))
    if not os.path.exists(creds):
        raise FileNotFoundError(f"credentials.json not found at {creds}")
    return os.path.basename(os.path.dirname(creds))

check("credentials.json reachable",  chk_credentials)

# -----------------------------------------------------------------------------
# 2. Database
# -----------------------------------------------------------------------------

section("2. Database")

from db.connection import get_connection

def _om_conn():
    return get_connection("om")

def chk_db_connect():
    conn = _om_conn()
    conn.execute("SELECT 1").fetchone()
    conn.close()
    return "PostgreSQL connected"

def chk_db_tables():
    conn = _om_conn()
    rows = conn.execute("""
        SELECT table_name FROM information_schema.tables
        WHERE table_schema = 'public'
    """).fetchall()
    tables = {r[0] for r in rows}
    conn.close()
    expected = {
        "site_registry", "inverter_registry", "vendor_contacts",
        "vendor_site_assignments", "invoice_history", "incident_tracker",
        "dispatch_log", "cf_daily_summary", "scan_log", "schema_version",
    }
    missing = expected - tables
    if missing:
        raise AssertionError(f"Missing tables: {missing}")
    return f"{len(tables)} tables"

def chk_db_sites():
    conn = _om_conn()
    n_sites     = conn.execute("SELECT COUNT(*) FROM site_registry").fetchone()[0]
    n_inverters = conn.execute("SELECT COUNT(*) FROM inverter_registry").fetchone()[0]
    n_invoices  = conn.execute("SELECT COUNT(*) FROM invoice_history").fetchone()[0]
    n_vendors   = conn.execute("SELECT COUNT(*) FROM vendor_contacts").fetchone()[0]
    conn.close()
    if n_sites == 0:
        raise AssertionError("site_registry is empty -- run setup_om_db.py")
    return f"{n_sites} sites, {n_inverters} inverters, {n_invoices} invoices, {n_vendors} vendors"

def chk_db_vendor_assignments():
    conn = _om_conn()
    rows = conn.execute("""
        SELECT vc.company_name,
               COUNT(vsa.vendor_id) AS n_assignments
        FROM vendor_contacts vc
        LEFT JOIN vendor_site_assignments vsa USING (vendor_id)
        GROUP BY vc.company_name
    """).fetchall()
    no_assign = [r[0] for r in rows if r[1] == 0]
    no_email_rows = conn.execute(
        "SELECT company_name FROM vendor_contacts "
        "WHERE dispatch_email IS NULL OR dispatch_email = ''"
    ).fetchall()
    conn.close()
    no_email = [r[0] for r in no_email_rows]
    msgs = []
    if no_assign:
        msgs.append(f"(!) {len(no_assign)} vendor(s) with no site assignments: {no_assign}")
    if no_email:
        msgs.append(f"(!) {len(no_email)} vendor(s) with no dispatch email: {no_email}")
    if msgs:
        for m in msgs:
            print(f"       {m}")
    return f"{len(rows)} vendors checked"

db_ok = check("PostgreSQL connection",        chk_db_connect)
if db_ok:
    check("All expected tables present",     chk_db_tables)
    check("Registry populated",              chk_db_sites)
    check("Vendor assignments",              chk_db_vendor_assignments)

# -----------------------------------------------------------------------------
# 3. Python imports
# -----------------------------------------------------------------------------

section("3. Python imports")

def chk_import(pkg):
    def _fn():
        __import__(pkg)
    return _fn

for pkg in ["google.auth", "google.oauth2.credentials",
            "googleapiclient.discovery", "openpyxl", "pdfplumber"]:
    check(f"import {pkg}", chk_import(pkg))

def chk_gemini_pkg():
    from google import genai  # noqa: F401
    return "google-genai package present"

def chk_gemini_key():
    import os
    import json
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        cfg = os.path.join(os.path.dirname(__file__), "../../../config/llm.json")
        if os.path.exists(cfg):
            key = json.loads(open(cfg).read()).get("gemini_api_key", "")
    if not key:
        raise AssertionError("GEMINI_API_KEY not set and not in config/llm.json")
    return "key present"

gemini_pkg = check("import google-genai",    chk_gemini_pkg)
if gemini_pkg:
    check("GEMINI_API_KEY configured",       chk_gemini_key)

# -----------------------------------------------------------------------------
# 4. Gmail token
# -----------------------------------------------------------------------------

def chk_gmail_token():
    with open(OM_CONFIG) as f:
        cfg = json.load(f)
    token_path = os.path.normpath(
        os.path.join(PROJECT_ROOT, cfg["email"]["token_file"]))
    if not os.path.exists(token_path):
        raise FileNotFoundError(
            f"Token not found at {token_path}\n"
            "       Run: python scripts\\setup_tasks_auth.py"
        )
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    scopes = ["https://mail.google.com/"]
    creds = Credentials.from_authorized_user_file(token_path, scopes)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            # Write back refreshed token
            with open(token_path, "w") as f:
                f.write(creds.to_json())
            return "token refreshed"
    account = cfg["email"].get("oauth_account", "?")
    return f"valid  ({account})"

# -----------------------------------------------------------------------------
# 5. Gmail connectivity (fetch 1 message)
# -----------------------------------------------------------------------------

def chk_gmail_connect():
    with open(OM_CONFIG) as f:
        cfg = json.load(f)
    token_path = os.path.normpath(
        os.path.join(PROJECT_ROOT, cfg["email"]["token_file"]))
    creds_path = os.path.normpath(
        os.path.join(PROJECT_ROOT, cfg["email"]["credentials_file"]))
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    scopes = ["https://mail.google.com/"]
    creds  = Credentials.from_authorized_user_file(token_path, scopes)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    svc    = build("gmail", "v1", credentials=creds, cache_discovery=False)
    result = svc.users().messages().list(
        userId="me", maxResults=1, q="from:powertrack@alsoenergy.com"
    ).execute()
    n = result.get("resultSizeEstimate", 0)
    return f"~{n} AE messages visible in inbox"

def chk_tasks_connect():
    return "skipped — Google Tasks removed from O&M workflow"

# -----------------------------------------------------------------------------
# 6. Dry-run parse (last 1 day of AE emails)
# -----------------------------------------------------------------------------

def chk_parse_dryrun():
    import subprocess
    result = subprocess.run(
        [sys.executable, os.path.join(SCRIPT_DIR, "1_parse_alsoEnergy.py"),
         "--dry-run", "--days", "3"],
        capture_output=True, text=True, timeout=120,
        cwd=PROJECT_ROOT
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Exit code {result.returncode}\n{result.stderr[-500:]}"
        )
    # Count processed/skipped/new lines
    lines = result.stdout.splitlines()
    new_inc    = sum(1 for l in lines if "NEW"     in l)
    enriched   = sum(1 for l in lines if "ENRICH"  in l)
    skipped    = sum(1 for l in lines if "skip"    in l)
    resolved   = sum(1 for l in lines if "RESOLVE" in l.upper())
    return (f"new={new_inc} enrich={enriched} resolved={resolved} "
            f"skipped={skipped} (dry-run, no DB writes)")

def chk_triage_dryrun():
    import subprocess
    result = subprocess.run(
        [sys.executable, os.path.join(SCRIPT_DIR, "2_triage.py"), "--dry-run"],
        capture_output=True, text=True, timeout=60,
        cwd=PROJECT_ROOT
    )
    if result.returncode != 0:
        raise RuntimeError(f"Exit code {result.returncode}\n{result.stderr[-300:]}")
    lines  = result.stdout.splitlines()
    high   = sum(1 for l in lines if "HIGH_PRIORITY" in l)
    batch  = sum(1 for l in lines if "BATCH"         in l)
    return f"HIGH_PRIORITY={high} BATCH={batch} (dry-run)"

def chk_dispatch_dryrun():
    import subprocess
    result = subprocess.run(
        [sys.executable, os.path.join(SCRIPT_DIR, "3_dispatch.py"), "--dry-run"],
        capture_output=True, text=True, timeout=60,
        cwd=PROJECT_ROOT
    )
    if result.returncode != 0:
        raise RuntimeError(f"Exit code {result.returncode}\n{result.stderr[-300:]}")
    lines  = result.stdout.splitlines()
    drafts = sum(1 for l in lines if "draft" in l.lower() or "DRY" in l)
    return f"{drafts} draft(s) would be created (dry-run)"

# -----------------------------------------------------------------------------
# Run auth-dependent checks
# -----------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true",
                        help="Skip Gmail connectivity checks and dry-run parse")
    args = parser.parse_args()

    if not args.quick:
        section("4. Gmail auth")
        token_ok = check("Gmail OAuth2 token valid", chk_gmail_token)
        if token_ok:
            check("Gmail API connectivity", chk_gmail_connect)
        else:
            print(f"{WARN} Skipping API connectivity checks -- fix token first")

        section("5. Dry-run pipeline (no DB writes, no emails sent)")
        parse_ok = check("1_parse_alsoEnergy.py --dry-run --days 3", chk_parse_dryrun)
        if parse_ok:
            check("2_triage.py --dry-run",             chk_triage_dryrun)
            check("3_dispatch.py --dry-run",            chk_dispatch_dryrun)

    # -- Summary ---------------------------------------------------------------
    print(f"\n{'=' * 55}")
    passed = sum(1 for ok, _, _ in results if ok)
    failed = sum(1 for ok, _, _ in results if not ok)
    print(f"  Results: {passed} passed, {failed} failed")
    if failed:
        print("\n  Failed checks:")
        for ok, label, msg in results:
            if not ok:
                print(f"    [FAIL] {label}: {msg}")
    print(f"{'=' * 55}\n")
    sys.exit(0 if failed == 0 else 1)

if __name__ == "__main__":
    main()
