"""
Phase A: Verify every agent folder is reachable via Google Drive API.

Run with:
    pytest tests/storage/test_gdrive_access.py -v

Prerequisites:
    1. Install: pip install google-api-python-client google-auth
    2. Authenticate:
         gcloud auth application-default login \
           --scopes=https://www.googleapis.com/auth/drive.readonly
    3. Share the "Your Company" My Drive folder with the service account:
         sipp-runner@<project-id>.iam.gserviceaccount.com  (Viewer or Contributor)

All tests are skipped automatically if ADC is not configured or the
"Your Company" folder is not accessible.
"""
from __future__ import annotations

import pytest

from tests.conftest import (
    GDRIVE_BASE_FOLDER,
    _list_children,
    _resolve_path,
)


# ── Prerequisite: base folder accessible ─────────────────────────────────────

def test_company_folder_found(gdrive):
    """'Your Company' must be findable in My Drive via ADC."""
    assert gdrive["base_id"], f"Folder '{GDRIVE_BASE_FOLDER}' not found in My Drive."
    print(f"\n  '{GDRIVE_BASE_FOLDER}' folder ID: {gdrive['base_id']}")


# ── O&M Manager ───────────────────────────────────────────────────────────────

def test_om_invoice_scan_base(gdrive):
    """My Drive/Your Company/Invoices must exist and contain OM - * subfolders."""
    folder_id = _resolve_path(gdrive["service"], gdrive["base_id"], "Invoices")
    assert folder_id, "Invoices folder not found under Your Company in My Drive"

    children = _list_children(gdrive["service"], folder_id)
    om_folders = [c for c in children if c.startswith("OM - ")]
    assert len(om_folders) > 0, (
        f"Invoices folder found but contains no 'OM - *' subfolders. "
        f"Found: {children[:10]}"
    )
    print(f"\n  Found {len(om_folders)} OM - * folders in Drive/Your Company/Invoices")


# ── AP Checker ────────────────────────────────────────────────────────────────

def test_ap_invoices_root(gdrive):
    folder_id = _resolve_path(gdrive["service"], gdrive["base_id"], "Invoices")
    assert folder_id, "Invoices folder not found in Drive"


def test_ap_inbox(gdrive):
    folder_id = _resolve_path(gdrive["service"], gdrive["base_id"], "Invoices/Inbox")
    assert folder_id, "Invoices/Inbox folder not found in Drive"
    children = _list_children(gdrive["service"], folder_id)
    print(f"\n  Inbox contains {len(children)} items in Drive")


# ── AR Checker — billing folder per LLC ───────────────────────────────────────

def _ppa_billing_paths():
    """(key, path) per LLC, straight from ar-config.json ``ppa_billing_base``.

    That value IS the folder the AR scanner walks, so the test checks the
    folders the agent will actually read. It was a hardcoded list of sanitized
    placeholder names, and then a path layout spelled out here: a tenant's
    folder tree is its own, and belongs in its config.
    """
    import json
    from core.config_loader import module_config_path
    path = module_config_path("ar-checker", "ar-config.json")
    if not path.exists():
        return []
    cfg = json.loads(path.read_text())
    out = []
    for name, llc in (cfg.get("llcs") or {}).items():
        rel = (llc or {}).get("ppa_billing_base") or ""
        if not rel or "CHANGE_ME" in rel or "CHANGE_ME" in name:
            continue
        out.append((name, rel))
    return out


@pytest.mark.parametrize("key,rel_path", _ppa_billing_paths())
def test_ar_ppa_billing(key, rel_path, gdrive):
    """Each LLC's billing folder must be found in Drive and contain items."""
    folder_id = _resolve_path(gdrive["service"], gdrive["base_id"], rel_path)
    assert folder_id, f"billing folder not found in Drive for {key}: {rel_path}"

    children = _list_children(gdrive["service"], folder_id)
    assert len(children) > 0, f"billing folder in Drive is empty for {key}"
    print(f"\n  {key}: {len(children)} items in the Drive billing folder")


# ── AR Checker — Bank Statements ──────────────────────────────────────────────

def _bank_statement_paths():
    """(key, statements_dir) per account, straight from bank-config.json.

    statements_dir IS the Drive path the downloader files into, so deriving them
    keeps this test honest against whatever accounts the tenant actually has —
    rather than a frozen list of sanitized "F&M - Entity1" style names.
    """
    import json
    from core.config_loader import module_config_path
    path = module_config_path("bank-downloader", "bank-config.json")
    if not path.exists():
        return []
    cfg = json.loads(path.read_text())
    out = []
    for bank_key, bank in (cfg.get("banks") or {}).items():
        for acct in bank.get("accounts_to_download") or []:
            rel = acct.get("statements_dir")
            if not rel or "CHANGE_ME" in rel:
                continue
            out.append((f"{bank_key}:{acct.get('acct_last4', '?')}", rel))
    return out


@pytest.mark.parametrize("key,rel_path", _bank_statement_paths())
def test_ar_bank_statements(key, rel_path, gdrive):
    """Each bank statement folder must be found in Drive and contain PDFs."""
    folder_id = _resolve_path(gdrive["service"], gdrive["base_id"], rel_path)
    assert folder_id, f"Bank statement folder not found in Drive for {key}: {rel_path}"

    children = _list_children(gdrive["service"], folder_id)
    pdfs = [c for c in children if c.lower().endswith(".pdf")]
    assert len(pdfs) > 0, (
        f"Bank statement folder in Drive contains no PDFs for {key}. "
        f"Items: {children[:5]}"
    )
    print(f"\n  {key}: {len(pdfs)} PDF(s) in Drive bank statement folder")


def _all_agent_paths() -> dict:
    """Every Drive path the agents use, derived from config.

    conftest's AGENT_PATHS held a frozen sanitized copy ("Entity 1 LLC",
    "F&M - Entity1"), so this summary reported MISSING for ten real folders that
    exist under their actual names. Deriving it from the same source the tests
    use means the map cannot desync from them.
    """
    paths = {
        "om_invoice_scan_base": "Invoices",
        "ap_invoices_root": "Invoices",
        "ap_inbox": "Invoices/Inbox",
    }
    paths.update({f"ar_ppa_{k}": v for k, v in _ppa_billing_paths()})
    paths.update({f"ar_bank_{k}": v for k, v in _bank_statement_paths()})
    return paths


# ── Summary ───────────────────────────────────────────────────────────────────

def test_summary_all_paths(gdrive):
    """Print a summary table of all agent paths and their Drive status."""
    svc = gdrive["service"]
    base = gdrive["base_id"]

    print("\n\n" + "=" * 70)
    print(f"  GOOGLE DRIVE ACCESS SUMMARY — base: My Drive/{GDRIVE_BASE_FOLDER}")
    print("=" * 70)

    results = []
    for key, rel in _all_agent_paths().items():
        folder_id = _resolve_path(svc, base, rel)
        if folder_id:
            count = len(_list_children(svc, folder_id))
            results.append(("OK", key, rel, count, folder_id))
        else:
            results.append(("MISSING", key, rel, 0, None))

    for status, key, rel, count, fid in sorted(results, key=lambda r: r[0]):
        marker = "✓" if status == "OK" else "✗"
        fid_short = fid[:12] + "..." if fid else "—"
        print(f"  {marker} [{status:7s}] {key:30s}  ({count:3d} items)  id={fid_short}")

    missing = [r for r in results if r[0] != "OK"]
    assert not missing, (
        f"{len(missing)} agent folder(s) not found in Google Drive — see table above.\n"
        f"Ensure the 'Your Company' folder is shared with the service account and "
        f"the folder structure matches the expected paths."
    )
