"""
GDrive access diagnostic test.

Tests every folder path that the agents depend on, using the same credentials
and logic as Cloud Run. Run this to diagnose service account permissions before
deploying a full agent run.

Usage
-----
Local (uses credentials/sipp-runner-key.json if present, else ADC):
    python tests/test_gdrive_access.py

Simulate Cloud Run env (uses K_JOB to trigger GDrive path):
    K_JOB=test python tests/test_gdrive_access.py

Cloud Run job (sipp-gdrive-test):
    gcloud run jobs execute sipp-gdrive-test --region us-central1 --wait

Exit codes
----------
    0  all required paths reachable
    1  one or more paths missing / API error
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

# Ensure repo root is on sys.path whether we run from repo root or tests/
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

# ---------------------------------------------------------------------------
# Agent path manifest
#
# Each entry: (label, provider-relative path, list_children?)
#   list_children=True  → also call list_folders/list_files and show names
#   list_children=False → just verify existence
# ---------------------------------------------------------------------------

PATHS_TO_CHECK: list[tuple[str, str, bool]] = [
    # ── Root-level folders ────────────────────────────────────────────────
    ("root:Project Construction and Operations",
     "Project Construction and Operations",         True),
    ("root:Financial Statements",
     "Financial Statements",                        True),
    ("root:Financial Statements/Bank Statements",
     "Financial Statements/Bank Statements",        True),
    ("root:Invoices",
     "Invoices",                                    True),
    ("root:Reports",
     "Reports",                                     False),

    # ── AR Checker — PPA Billing folder per LLC ───────────────────────────
    ("ar:Entity 1 LLC",
     "Project Construction and Operations/Entity 1 LLC",           True),
    ("ar:Entity1 PPA Billing",
     "Project Construction and Operations/Entity 1 LLC/PPA Billing", True),
    ("ar:Entity2 PPA Billing",
     "Project Construction and Operations/Entity 2 LLC/PPA Billing", True),
    ("ar:Entity3 PPA Billing",
     "Project Construction and Operations/Entity 3 LLC/PPA Billing", True),
    ("ar:Entity4 PPA Billing",
     "Project Construction and Operations/Entity 4 LLC/PPA Billing", True),
    ("ar:Entity5 PPA Billing",
     "Project Construction and Operations/Entity 5 LLC/PPA Billing", True),
    ("ar:Bayport PPA Billing",
     "Project Construction and Operations/Entity 6 LLC/PPA Billing", True),
    ("ar:Crestline PPA Billing",
     "Project Construction and Operations/Entity 7 LLC/PPA Billing", True),
    ("ar:Entity8 PPA Billing",
     "Project Construction and Operations/Entity 8 LLC/PPA Billing", True),

    # ── AP Checker ────────────────────────────────────────────────────────
    ("ap:AP Inbox",
     "Invoices/AP Inbox",                           False),

    # ── Bank Downloader ───────────────────────────────────────────────────
    ("bank:Bank Statements/2025",
     "Financial Statements/Bank Statements/2025",   False),
]


# ---------------------------------------------------------------------------
# Diagnostic helpers — raw Drive API calls that bypass GDriveFileStore
# ---------------------------------------------------------------------------

def get_auth_info(svc) -> str:
    """Return a human-readable description of the credentials being used."""
    try:
        creds = svc._http.credentials
        cls = type(creds).__name__
        sa = getattr(creds, "service_account_email", None)
        if sa:
            return f"{cls} — service_account={sa}"
        return cls
    except Exception as e:
        return f"(could not inspect: {e})"


def raw_list_children(svc, folder_id: str, max_items: int = 30) -> list[dict]:
    """
    Call files().list() directly with corpora=allDrives to enumerate a folder.
    Returns raw Drive API file dicts.
    """
    q = f"'{folder_id}' in parents and trashed=false"
    resp = svc.files().list(
        q=q,
        fields="files(id,name,mimeType,owners)",
        pageSize=max_items,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
        corpora="allDrives",
    ).execute()
    return resp.get("files", [])


def raw_get_file(svc, file_id: str) -> dict | None:
    """Try files().get() to verify the SA can access a specific file/folder by ID."""
    try:
        return svc.files().get(
            fileId=file_id,
            fields="id,name,mimeType,owners,permissions",
            supportsAllDrives=True,
        ).execute()
    except Exception as e:
        return {"error": str(e)}


def raw_list_shared_drives(svc) -> list[dict]:
    """List all Shared Drives the SA can see."""
    try:
        resp = svc.drives().list(pageSize=10).execute()
        return resp.get("drives", [])
    except Exception as e:
        return [{"error": str(e)}]


# PPA Billing paths for deep listing (Step 6)
PPA_BILLING_PATHS: list[tuple[str, str]] = [
    ("Entity 1 LLC",
     "Project Construction and Operations/Entity 1 LLC/PPA Billing"),
    ("Entity 2 LLC",
     "Project Construction and Operations/Entity 2 LLC/PPA Billing"),
    ("Entity 3 LLC",
     "Project Construction and Operations/Entity 3 LLC/PPA Billing"),
    ("Entity 4 LLC",
     "Project Construction and Operations/Entity 4 LLC/PPA Billing"),
    ("Entity 5 LLC",
     "Project Construction and Operations/Entity 5 LLC/PPA Billing"),
    ("Entity 6 LLC",
     "Project Construction and Operations/Entity 6 LLC/PPA Billing"),
    ("Entity 7 LLC",
     "Project Construction and Operations/Entity 7 LLC/PPA Billing"),
    ("Entity 8 LLC",
     "Project Construction and Operations/Entity 8 LLC/PPA Billing"),
]


def deep_list_ppa(store, project_co: str, ppa_path: str) -> bool:
    """
    List month subfolders + files inside a PPA Billing folder.
    Returns True if at least one file was found anywhere under the path.
    """
    t0 = time.monotonic()
    try:
        month_folders = store.list_folders(ppa_path)
    except Exception as e:
        print(f"  [FAIL] {project_co}: list_folders({ppa_path!r}) → {e}")
        sys.stdout.flush()
        return False

    if not month_folders:
        print(f"  [WARN] {project_co}: PPA Billing exists but has 0 month subfolders")
        sys.stdout.flush()
        return False

    total_files = 0
    print(f"  [OK]   {project_co}  ({len(month_folders)} month folders, {(time.monotonic()-t0)*1000:.0f}ms)")
    for mf in sorted(month_folders, key=lambda x: x["name"]):
        month_path = mf["path"]
        try:
            files = store.list_files(month_path)
            total_files += len(files)
            if files:
                for f in files[:8]:
                    size_kb = f.get("size", 0) / 1024
                    mod = f.get("modified", "")[:10]
                    print(f"         {mf['name']}/{f['name']}  ({size_kb:.1f} KB, {mod})")
            else:
                print(f"         {mf['name']}/ (empty)")
        except Exception as e:
            print(f"         {mf['name']}/ ERROR: {e}")
    sys.stdout.flush()
    return total_files > 0


# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------

class Result:
    def __init__(self, label: str, path: str):
        self.label = label
        self.path = path
        self.ok = False
        self.children: list[str] = []
        self.error = ""
        self.ms = 0.0


# NOTE: not named test_* — this is a helper called from main(), not a pytest
# test. Under a test_* name pytest collects it and errors with
# "fixture 'store' not found", because its parameters look like fixtures.
def probe_paths(store, paths: list[tuple]) -> list[Result]:
    results = []
    for label, rel_path, want_children in paths:
        r = Result(label, rel_path)
        t0 = time.monotonic()
        try:
            found = store.exists(rel_path)
            if found:
                r.ok = True
                if want_children:
                    try:
                        folders = store.list_folders(rel_path)
                        files   = store.list_files(rel_path)
                        r.children = [i["name"] for i in (folders + files)[:15]]
                    except Exception as e:
                        r.error = f"exists but list failed: {e}"
            else:
                r.ok = False
                r.error = "not found"
        except Exception as e:
            r.ok = False
            r.error = str(e)
        r.ms = (time.monotonic() - t0) * 1000

        sym = "PASS" if r.ok else "FAIL"
        print(f"  [{sym}] {label:<50}  ({r.ms:.0f}ms)")
        if not r.ok:
            print(f"         └─ {r.error}")
        elif r.children:
            print(f"         └─ children: {r.children}")
        sys.stdout.flush()
        results.append(r)
    return results


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    from core.config_loader import get_config
    cfg = get_config("storage")

    base_folder     = cfg.get("gdrive_base_folder", "Your Company")
    base_folder_id  = os.getenv("GDRIVE_BASE_FOLDER_ID") or cfg.get("gdrive_base_folder_id")
    on_cloud_run    = bool(os.getenv("K_SERVICE") or os.getenv("K_JOB") or os.getenv("CLOUD_RUN"))

    div = "=" * 70
    print(f"\n{div}")
    print("  GDrive Access Diagnostic")
    print(f"  Repo root     : {REPO_ROOT}")
    print(f"  Base folder   : {base_folder}")
    print(f"  Base folder ID: {base_folder_id or '(none — will name-search)'}")
    print(f"  Cloud Run env : {on_cloud_run}")
    print(f"  K_JOB         : {os.getenv('K_JOB', '(not set)')}")
    print(f"{div}\n")
    sys.stdout.flush()

    # ── 1. Build Drive service (same logic as GDriveFileStore._build_service) ──
    print("Step 1: Building Drive service...")
    from core.providers.storage.gdrive import GDriveFileStore
    try:
        store = GDriveFileStore(
            base_folder_name=base_folder,
            base_folder_id=base_folder_id or None,
        )
        svc = store._svc
        print(f"  Auth     : {get_auth_info(svc)}")
        print(f"  Base ID  : {store._id_cache.get('', '(not cached)')}")
        print(f"  Shared D : {store._drive_id or '(My Drive / regular folder)'}")
    except Exception as e:
        print(f"  FATAL: Could not build GDriveFileStore: {e}")
        import traceback; traceback.print_exc()
        return 1
    sys.stdout.flush()

    base_id = store._id_cache.get("", base_folder_id)

    # ── 2. Verify the SA can GET the base folder by ID ──────────────────────
    print(f"\nStep 2: Verify SA can GET base folder (id={base_id})...")
    info = raw_get_file(svc, base_id)
    if "error" in info:
        print(f"  FAIL: files().get({base_id}) → {info['error']}")
    else:
        print(f"  PASS: name='{info.get('name')}' mimeType={info.get('mimeType')}")
    sys.stdout.flush()

    # ── 3. Raw enumerate the base folder ────────────────────────────────────
    print("\nStep 3: Raw files().list() of base folder children (corpora=allDrives)...")
    raw_children = raw_list_children(svc, base_id)
    if not raw_children:
        print("  WARNING: files().list() returned 0 children — SA cannot see inside the base folder.")
        print("  Fix: Share the 'Your Company' folder with the service account as Viewer or higher,")
        print("       then choose 'Apply to all items inside' when prompted.")
    else:
        print(f"  PASS: {len(raw_children)} items visible:")
        for f in raw_children:
            owners = [o.get("emailAddress","?") for o in f.get("owners",[])]
            print(f"    - {f['name']:<55} id={f['id']}  owners={owners}")
    sys.stdout.flush()

    # ── 4. List Shared Drives the SA belongs to ──────────────────────────────
    print("\nStep 4: Shared Drives visible to this SA...")
    drives = raw_list_shared_drives(svc)
    if not drives or "error" in (drives[0] if drives else {}):
        print(f"  (none or error: {drives})")
    else:
        for d in drives:
            print(f"  - {d.get('name')} (id={d.get('id')})")
    sys.stdout.flush()

    # ── 5. Test each agent path via GDriveFileStore ──────────────────────────
    print(f"\nStep 5: Testing {len(PATHS_TO_CHECK)} agent paths via GDriveFileStore...")
    print("-" * 70)
    results = probe_paths(store, PATHS_TO_CHECK)

    passed = sum(1 for r in results if r.ok)
    failed = sum(1 for r in results if not r.ok)

    print(f"\n{div}")
    print(f"  Results: {passed} passed, {failed} failed")
    print(f"{div}")

    if failed:
        print("\nFailed paths — share these folders with the service account:")
        for r in results:
            if not r.ok:
                print(f"  FAIL  {r.label}")
                print(f"        path  : {r.path}")
                print(f"        error : {r.error}")

    # ── 6. Deep list: month subfolders + PDF files inside each PPA Billing dir ─
    print(f"\n{div}")
    print("  Step 6: Deep-list PPA Billing folders — month subfolders + files")
    print(f"{div}")
    sys.stdout.flush()
    ppa_ok = 0
    ppa_fail = 0
    for project_co, ppa_path in PPA_BILLING_PATHS:
        found = deep_list_ppa(store, project_co, ppa_path)
        if found:
            ppa_ok += 1
        else:
            ppa_fail += 1

    print(f"\n{div}")
    print(f"  PPA deep-list: {ppa_ok} LLCs have files, {ppa_fail} empty/missing")
    print(f"{div}")
    sys.stdout.flush()

    if failed or ppa_fail:
        return 1
    print("\nAll paths accessible and PPA Billing folders contain files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
