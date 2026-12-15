"""
setup_om_db.py -- One-time setup for O&M Manager database.

Run this before first use, and re-run with --refresh-invoices any time
new invoices have been filed to the Invoices/OM - [Project] - [Vendor] folder
(accessed via GDrive API per config/storage.json).

Usage:
  python scripts\\setup_om_db.py                  # Full setup (schema + registry + invoice import)
  python scripts\\setup_om_db.py --refresh-invoices   # Re-scan Invoices for 2026+ invoices only
  python scripts\\setup_om_db.py --dry-run             # Show what would be imported, no DB writes
  python scripts\\setup_om_db.py --rebuild-registry    # Rebuild site+inverter registry from CF Excel
"""

import sys
import os
import json
import re
import argparse
import csv
from datetime import datetime

# -- Resolve project root ----------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)

# Load business config
from core.config_loader import get_config, module_config_path
from types import SimpleNamespace
_company = get_config("company-profile")
CONFIG = SimpleNamespace(**{k: v for k, v in _company.items() if isinstance(k, str)})
COMPANY_NAME = CONFIG.company_name

# Optional LLM helper. The file is ``llm-helper.py`` (hyphen), which ``import
# llm_helper`` can never find — that import always failed and every LLM tier
# below was silently dead. Loaded by path now; the loader logs which path is on.
from core.script_loader import try_load_script  # noqa: E402
_oh = try_load_script(os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm-helper.py"),
                      "llm_helper", what="O&M LLM helper")
_LLM_OK = _oh is not None

from db.connection import get_connection

def open_db():
    """Open a connection to the OM database (Cloud SQL or SQLite fallback)."""
    return get_connection("om")

def save_db(conn):
    """Commit and close the database connection."""
    conn.commit()

# -- Load configs -------------------------------------------------------------
def load_config():
    config_path = module_config_path("om-manager", "om-config.json")
    with open(config_path, encoding="utf-8") as f:
        return json.load(f)

def load_site_map():
    map_path = module_config_path("om-manager", "ae-site-map.json")
    if not os.path.exists(map_path):
        print(f"\n  (!) ae-site-map.json not found at {map_path}")
        print("      Site-registry seeding needs it. Place it in "
              "config/local/modules/om-manager/ and re-run.")
        return {}
    with open(map_path, encoding="utf-8") as f:
        return json.load(f)

# -- kW derivation from model string ------------------------------------------
KW_PATTERNS = [
    # Explicit kW in model name: "CORE-1 62kW" or "INVERTER 1 - 60k"
    (r'(\d+(?:\.\d+)?)\s*kw\b', 1.0),    # 62kW, 60kW
    (r'(\d+(?:\.\d+)?)\s*k\b', 1.0),     # 60k
    # CPS/CHINT/SMA model numbers: SCA50KTL, SCA60KTL, SCA36KTL
    (r'SCA\s*(\d+)KTL', 1.0),
    # SMA PEAK3: "125-US", "SHP 125"
    (r'PEAK3?\s*(\d+)-US', 1.0),
    (r'SHP\s+(\d+)', 1.0),
    # SMA Sunny Tripower Core1 50-US -> 50kW
    (r'Core1?\s*(\d+)-US', 1.0),
    # Generic: "Inv - WEST 125" or trailing number before capacity
    (r'(\d{2,3})-US', 1.0),
]

def derive_kw_from_model(model_string):
    """Return rated kW derived from model string, or None if unknown."""
    if not model_string:
        return None
    s = model_string.upper()
    for pattern, multiplier in KW_PATTERNS:
        m = re.search(pattern, s, re.IGNORECASE)
        if m:
            try:
                kw = float(m.group(1)) * multiplier
                if 5 <= kw <= 500:   # sanity check: realistic inverter size
                    return kw
            except ValueError:
                continue
    return None

def clean_inverter_name(full_name):
    """Strip ' capacity (DC)' suffix and normalize whitespace."""
    name = re.sub(r'\s*capacity\s*\(DC\)\s*$', '', full_name, flags=re.IGNORECASE)
    return name.strip()

# -- Step 1: Populate site_registry from ae-site-map.json ---------------------
def populate_site_registry(conn, site_map, dry_run=False):
    print("\n-- Step 1: Site Registry ------------------------------------------")
    llc_details = site_map.get("llc_details", {})
    inserted = 0
    skipped = 0

    for project_co, details in llc_details.items():
        row = {
            "project_co": project_co,
            "short_name": details.get("short_name"),
            "customer": details.get("customer"),
            "region": details.get("region"),
            "system_kw_dc": details.get("system_kw_dc"),
            "ppa_rate_per_kwh": details.get("ppa_rate_per_kwh", 0.0),
            "sun_hours_default": None,
            "sun_hours_source": details.get("sun_hours_source", "default_ca"),
        }
        print(f"  {'[DRY RUN] Would insert' if dry_run else 'Inserting'}: {project_co} "
              f"({details.get('region')}, {details.get('system_kw_dc')} kWDC)")
        if not dry_run:
            conn.execute("""
                INSERT INTO site_registry
                    (project_co, short_name, customer, region, system_kw_dc,
                     ppa_rate_per_kwh, sun_hours_default, sun_hours_source)
                VALUES
                    (:project_co, :short_name, :customer, :region, :system_kw_dc,
                     :ppa_rate_per_kwh, :sun_hours_default, :sun_hours_source)
                ON CONFLICT(project_co) DO UPDATE SET
                    system_kw_dc   = excluded.system_kw_dc,
                    updated_at     = CURRENT_TIMESTAMP
            """, row)
            inserted +=1

    if not dry_run:
        conn.commit()
    print(f"  -> {'Would process' if dry_run else 'Processed'} {len(llc_details)} LLC sites.")

# -- Step 2: Build inverter registry from CF Excel -----------------------------
def build_inverter_registry(conn, config, site_map, dry_run=False):
    print("\n-- Step 2: Inverter Registry (from CF Excel) ----------------------")

    # Find CF Excel in data/ subdir first, then project root (backward compat)
    data_dir = os.path.join(PROJECT_ROOT, config["paths"].get("data_dir", "data"))
    search_dirs = [data_dir, PROJECT_ROOT]
    cf_file = None
    for search_dir in search_dirs:
        if not os.path.isdir(search_dir):
            continue
        matches = [f for f in os.listdir(search_dir)
                   if 'Capacity Factors' in f and f.endswith('.xlsx')]
        if matches:
            cf_file = os.path.join(search_dir, matches[0])
            print(f"  Reading: {matches[0]}  (from {os.path.relpath(search_dir, PROJECT_ROOT)}/)")
            break

    if not cf_file:
        print("  (!) No Capacity Factors Excel found in data/ or project root.")
        print("    Copy today's CF attachment to data/ and re-run with --rebuild-registry")
        return

    try:
        import openpyxl
    except ImportError:
        print("  [X] openpyxl not installed. Run: pip install openpyxl --break-system-packages")
        return

    wb = openpyxl.load_workbook(cf_file, data_only=True)
    ws = wb.active

    site_to_llc = site_map.get("site_to_llc", {})
    llc_site_ids = {}  # project_co -> site_id

    # Pre-fetch site IDs
    for row in conn.execute("SELECT site_id, project_co FROM site_registry"):
        llc_site_ids[row["project_co"]] = row["site_id"]

    # Parse stacked blocks
    # Block header pattern: row[0] == 'Timestamp', row[1] is a site name string
    all_rows = list(ws.iter_rows(values_only=True))
    inserted = 0
    skipped = 0
    unknown_sites = set()

    i = 0
    while i < len(all_rows):
        row = all_rows[i]
        # Detect block header: col A = 'Timestamp', col B = a known site name string
        if row[0] == 'Timestamp' and row[1] and isinstance(row[1], str):
            site_name = row[1]  # site name (repeated across columns for each inverter)
            # Next row has inverter names
            if i + 1 >= len(all_rows):
                break
            inv_row = all_rows[i + 1]

            # Collect inverter names (cols B onwards, skip None)
            inverter_names = []
            for col_idx in range(1, len(inv_row)):
                val = inv_row[col_idx]
                if val and isinstance(val, str):
                    inverter_names.append(val)
                elif val is None and inverter_names:
                    break  # end of this site's inverters

            # Look up LLC
            project_co = site_to_llc.get(site_name)
            if not project_co:
                unknown_sites.add(site_name)
                i += 1
                continue

            site_id = llc_site_ids.get(project_co)
            if not site_id:
                print(f"  (!) Site ID not found for LLC: {project_co}")
                i += 1
                continue

            for inv_full_name in inverter_names:
                inv_clean = clean_inverter_name(inv_full_name)
                # Parse model string (everything before " - Inv" or generic)
                model_string = None
                m = re.match(r'^(.+?)\s*[--]\s*Inv\b', inv_clean, re.IGNORECASE)
                if m:
                    model_string = m.group(1).strip()
                else:
                    model_string = inv_clean  # use full name as model fallback

                rated_kw = derive_kw_from_model(model_string or inv_clean)

                if dry_run:
                    print(f"  [DRY] {site_name} | {inv_clean} | model={model_string} | kW={rated_kw}")
                else:
                    conn.execute("""
                        INSERT INTO inverter_registry
                            (site_id, ae_site_name, ae_inverter_name, ae_inverter_full,
                             model_string, rated_kw)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(ae_site_name, ae_inverter_name) DO UPDATE SET
                            model_string = excluded.model_string,
                            rated_kw     = COALESCE(inverter_registry.rated_kw, excluded.rated_kw)
                    """, (site_id, site_name, inv_clean, inv_full_name,
                          model_string, rated_kw))
                    inserted +=1

        i += 1

    if not dry_run:
        conn.commit()

    if unknown_sites:
        print("\n  (!) Sites in CF Excel not found in ae-site-map.json:")
        for s in sorted(unknown_sites):
            print(f"    - {s}")

    # Summary
    inv_count = conn.execute("SELECT COUNT(*) AS n FROM inverter_registry").fetchone()["n"]
    known_kw = conn.execute(
        "SELECT COUNT(*) AS n FROM inverter_registry WHERE rated_kw IS NOT NULL").fetchone()["n"]
    unknown_kw = conn.execute(
        "SELECT COUNT(*) AS n FROM inverter_registry WHERE rated_kw IS NULL").fetchone()["n"]
    print(f"\n  Inverter registry: {inv_count} total | {known_kw} kW known | {unknown_kw} kW unknown")
    if unknown_kw > 0:
        print("  -> Run step 2b (enrich from Hardware Config CSV) to fill in missing kW values")

# -- Step 2b: Enrich inverter kW from Hardware Config CSV ---------------------
def enrich_from_hardware_config(conn, config, site_map, dry_run=False):
    """Read Hardware Config CSV and update rated_kw for inverters where it is still NULL."""
    print("\n-- Step 2b: Enrich Inverter kW from Hardware Config CSV -----------")

    data_dir = os.path.join(PROJECT_ROOT, config["paths"].get("data_dir", "data"))
    hw_file = None
    if os.path.isdir(data_dir):
        for fname in os.listdir(data_dir):
            if "Hardware Config" in fname and fname.lower().endswith(".csv"):
                hw_file = os.path.join(data_dir, fname)
                break

    if not hw_file:
        print("  (!) No 'Hardware Config' CSV found in data/ -- skipping")
        return

    print(f"  Reading: {os.path.basename(hw_file)}")

    updated = 0
    no_kw   = 0
    current_site = None

    with open(hw_file, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        for row in reader:
            if not row or not any(c.strip() for c in row):
                continue
            col_a = row[0].strip()
            # Block header: "Timestamp" in col A, site name in col B
            if col_a == "Timestamp" and len(row) > 1 and row[1].strip():
                current_site = row[1].strip()
                continue
            if not current_site:
                continue
            if len(row) < 5:
                continue
            device_name = (row[2] or "").strip()
            device_type = (row[3] or "").strip()
            hw_model    = (row[4] or "").strip()

            if device_type.lower() != "pv system inverter":
                continue
            if not device_name or not hw_model:
                continue

            rated_kw = derive_kw_from_model(hw_model)
            if rated_kw is None:
                no_kw += 1
                if dry_run:
                    print(f"  [DRY] no-kw  {current_site} | {device_name} | {hw_model}")
                continue

            if dry_run:
                print(f"  [DRY] {current_site} | {device_name} | {hw_model} => {rated_kw} kW")
                updated += 1
            else:
                n = conn.execute("""
                    UPDATE inverter_registry
                    SET model_string = ?, rated_kw = ?
                    WHERE ae_site_name = ? AND ae_inverter_name = ?
                      AND rated_kw IS NULL
                """, (hw_model, rated_kw, current_site, device_name)).rowcount
                updated += n

    if not dry_run:
        conn.commit()

    print(f"  -> Updated {updated} inverter kW values from hardware config")
    if no_kw:
        print(f"  -> {no_kw} inverter row(s) had no parseable kW in model string")

    # Apply manual kw_overrides from om-config.json
    # Format: list of {ae_inverter_name, rated_kw, ae_site_name (optional)}
    overrides = config.get("kw_overrides", [])
    if overrides:
        print(f"\n  Applying {len(overrides)} manual kW override(s) from om-config.json...")
        ov_updated = 0
        for entry in overrides:
            inv_name = entry.get("ae_inverter_name", "").strip()
            kw_val   = entry.get("rated_kw")
            site_flt = entry.get("ae_site_name", "").strip()
            if not inv_name or kw_val is None:
                continue
            if site_flt:
                sql_sel = "SELECT ae_site_name FROM inverter_registry WHERE ae_site_name=? AND ae_inverter_name=? AND rated_kw IS NULL"
                sql_upd = "UPDATE inverter_registry SET rated_kw=?, rated_kw_confirmed=1 WHERE ae_site_name=? AND ae_inverter_name=? AND rated_kw IS NULL"
                sel_args = (site_flt, inv_name)
                upd_args = (kw_val, site_flt, inv_name)
            else:
                sql_sel = "SELECT ae_site_name FROM inverter_registry WHERE ae_inverter_name=? AND rated_kw IS NULL"
                sql_upd = "UPDATE inverter_registry SET rated_kw=?, rated_kw_confirmed=1 WHERE ae_inverter_name=? AND rated_kw IS NULL"
                sel_args = (inv_name,)
                upd_args = (kw_val, inv_name)
            if dry_run:
                rows = conn.execute(sql_sel, sel_args).fetchall()
                for row in rows:
                    print(f"  [DRY] override {row['ae_site_name']} | {inv_name} => {kw_val} kW")
                    ov_updated += 1
            else:
                n = conn.execute(sql_upd, upd_args).rowcount
                ov_updated += n
        if not dry_run:
            conn.commit()
        print(f"  -> Applied overrides to {ov_updated} inverter row(s)")

# -- Step 3: Import Excel invoice history (2021-2025) -------------------------
def import_invoice_excel(conn, config, site_map, dry_run=False):
    print("\n-- Step 3: Invoice History (Excel 2021-2025) ----------------------")

    excel_name = config["paths"].get("invoice_history_excel", f"data/{COMPANY_NAME} - OM Cost Analysis.xlsx")
    # Path in config may be relative to PROJECT_ROOT (e.g. "data/...") or just a filename
    if os.path.isabs(excel_name):
        candidates = [excel_name]
    else:
        candidates = [
            os.path.join(PROJECT_ROOT, excel_name),          # e.g. data/<Company>...
            os.path.join(PROJECT_ROOT, os.path.basename(excel_name)),  # root fallback
            os.path.join(os.path.expanduser("~"), "Downloads", os.path.basename(excel_name)),
        ]
    excel_path = next((c for c in candidates if os.path.exists(c)), None)

    if not excel_path:
        print(f"  (!) Invoice Excel not found: {excel_name}")
        print("    Copy it to data/ and re-run.")
        return

    print(f"  Reading: {os.path.basename(excel_path)}")

    try:
        import openpyxl
    except ImportError:
        print("  [X] openpyxl not installed.")
        return

    invoice_project_map = site_map.get("invoice_project_name_map", {})

    wb = openpyxl.load_workbook(excel_path, data_only=True)
    ws = wb["Invoice Detail"]

    inserted = 0
    skipped = 0
    errors = 0

    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i < 2:  # Skip title row and header row
            continue
        if not row[0]:  # Skip blank rows
            continue

        project_short, vendor, invoice_num, invoice_date, year, amount, cost_type, notes = \
            row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7]

        # Resolve Project Co
        project_co = invoice_project_map.get(str(project_short).strip())
        if not project_co:
            # Try partial match
            for k, v in invoice_project_map.items():
                if k.lower() in str(project_short).lower():
                    project_co = v
                    break
        if not project_co:
            project_co = str(project_short)  # fallback: use as-is

        # Normalize date
        if isinstance(invoice_date, datetime):
            date_str = invoice_date.strftime("%Y-%m-%d")
        elif isinstance(invoice_date, str):
            try:
                date_str = datetime.strptime(invoice_date, "%m/%d/%Y").strftime("%Y-%m-%d")
            except ValueError:
                date_str = invoice_date
        else:
            date_str = str(invoice_date) if invoice_date else None

        try:
            amount_float = float(amount) if amount else 0.0
        except (ValueError, TypeError):
            amount_float = 0.0

        record = {
            "project_co": project_co,
            "project_short": str(project_short).strip(),
            "vendor_name": str(vendor).strip() if vendor else "Unknown",
            "invoice_num": str(invoice_num).strip() if invoice_num else None,
            "invoice_date": date_str,
            "year": int(year) if year else None,
            "amount_usd": amount_float,
            "cost_type": str(cost_type).strip() if cost_type else "Unknown",
            "notes": str(notes).strip() if notes else None,
            "source": "excel_import",
        }

        if dry_run:
            print(f"  [DRY] {record['project_short']} | {record['vendor_name']} | "
                  f"${record['amount_usd']:.2f} | {record['cost_type']} | {record['invoice_date']}")
            inserted +=1
            continue

        try:
            conn.execute("""
                INSERT INTO invoice_history
                    (project_co, project_short, vendor_name, invoice_num, invoice_date,
                     year, amount_usd, cost_type, notes, source)
                VALUES
                    (:project_co, :project_short, :vendor_name, :invoice_num, :invoice_date,
                     :year, :amount_usd, :cost_type, :notes, :source)
                ON CONFLICT(vendor_name, invoice_num, invoice_date) DO NOTHING
            """, record)
            inserted +=1
        except Exception as e:
            print(f"  [X] Row {i}: {e} -- {record}")
            errors +=1

    if not dry_run:
        conn.commit()

    print(f"  -> {'Would import' if dry_run else 'Imported'}: {inserted} invoices | "
          f"Errors: {errors}")

# -- Step 4: Seed known vendors from invoice history ---------------------------
def seed_vendors_from_history(conn, dry_run=False):
    print("\n-- Step 4: Seed Vendor Contacts (from invoice history) ------------")

    vendors = conn.execute(
        "SELECT DISTINCT vendor_name FROM invoice_history ORDER BY vendor_name"
    ).fetchall()

    inserted = 0
    for row in vendors:
        vendor_name = row["vendor_name"]
        if dry_run:
            print(f"  [DRY] Would seed vendor: {vendor_name}")
            inserted +=1
            continue
        conn.execute("""
            INSERT INTO vendor_contacts (company_name)
            VALUES (?)
            ON CONFLICT(company_name) DO NOTHING
        """, (vendor_name,))
        inserted +=1

    if not dry_run:
        conn.commit()

    print(f"  -> {'Would seed' if dry_run else 'Seeded'} {inserted} vendors.")
    print("  (!) ACTION REQUIRED: Add dispatch_email + contact_name for each vendor:")
    print("    UPDATE vendor_contacts SET dispatch_email='...', contact_name='...' WHERE company_name='...';")

# -- Step 4b: Import vendor-contacts.json into vendor_contacts + assignments ---
def refresh_vendor_contacts(conn, config, dry_run=False):
    print("\n-- Step 4b: Refresh Vendor Contacts (from vendor-contacts.json) ---")

    # Local-first: the real contacts live in config/local/modules/om-manager/,
    # so a direct PROJECT_ROOT read finds nothing and the refresh silently no-ops.
    vc_file = str(module_config_path(
        "om-manager", config["paths"].get("vendor_contacts_file", "vendor-contacts.json")))
    if not os.path.exists(vc_file):
        print(f"  (!) Not found: {vc_file}")
        return

    with open(vc_file, encoding="utf-8") as f:
        data = json.load(f)

    vendors = data.get("vendors", [])

    # Purge any vendors in the DB that are NOT in vendor-contacts.json
    # (e.g. auto-imported from invoice history in a previous run)
    # Must delete vendor_site_assignments first to satisfy FK constraint.
    if not dry_run:
        vc_names = [v.get("company_name", "").strip() for v in vendors if v.get("company_name")]
        if vc_names:
            placeholders = ",".join("?" * len(vc_names))
            # Remove assignments for vendors being deleted
            conn.execute(
                f"""DELETE FROM vendor_site_assignments
                    WHERE vendor_id IN (
                        SELECT vendor_id FROM vendor_contacts
                        WHERE company_name NOT IN ({placeholders})
                    )""",
                vc_names
            )
            removed = conn.execute(
                f"DELETE FROM vendor_contacts WHERE company_name NOT IN ({placeholders})",
                vc_names
            ).rowcount
            if removed:
                print(f"  -> Removed {removed} vendor(s) not in vendor-contacts.json")

    # Build LLC -> site list map from _all_ae_site_names block in JSON
    llc_site_map = {}
    ae_names_block = data.get("_all_ae_site_names", {})
    for key, val in ae_names_block.items():
        if isinstance(val, list):
            llc_site_map[key] = val   # key is Project Co, val is list of AE site names

    # Also load from AE_SITE_MAP for authoritative resolution
    ae_map_path = module_config_path("om-manager", config["paths"].get("ae_site_map", "ae-site-map.json"))
    if os.path.exists(ae_map_path):
        with open(ae_map_path, encoding="utf-8") as f:
            ae_data = json.load(f)
        site_to_llc = ae_data.get("site_to_llc", {})
        # Build reverse: llc -> [ae_site_names]
        llc_to_sites_ae = {}
        for site, llc in site_to_llc.items():
            llc_to_sites_ae.setdefault(llc, []).append(site)
        # Merge into llc_site_map
        for llc, sites in llc_to_sites_ae.items():
            llc_site_map[llc] = sites

    # Pre-fetch site_registry so we can resolve site_id
    site_rows = conn.execute("SELECT site_id, project_co FROM site_registry").fetchall()
    llc_to_site_id = {r["project_co"]: r["site_id"] for r in site_rows}

    imported = 0
    skipped  = 0

    for v in vendors:
        company  = v.get("company_name", "").strip()
        contact  = v.get("contact_name", "").strip() or None
        email    = v.get("dispatch_email", "").strip() or None
        phone    = v.get("phone", "").strip() or None
        specialty = v.get("specialty", "").strip() or None
        notes    = v.get("notes", "").strip() or None

        if not company:
            continue

        if not dry_run:
            conn.execute("""
                INSERT INTO vendor_contacts
                    (company_name, contact_name, dispatch_email, phone, specialty, notes)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(company_name) DO UPDATE SET
                    contact_name   = excluded.contact_name,
                    dispatch_email = excluded.dispatch_email,
                    phone          = excluded.phone,
                    specialty      = excluded.specialty,
                    notes          = excluded.notes,
                    updated_at     = CURRENT_TIMESTAMP
            """, (company, contact, email, phone, specialty, notes))

            vendor_id = conn.execute(
                "SELECT vendor_id FROM vendor_contacts WHERE company_name = ?", (company,)
            ).fetchone()["vendor_id"]

            # Resolve site_assignments -> site IDs and upsert vendor_site_assignments
            conn.execute(
                "DELETE FROM vendor_site_assignments WHERE vendor_id = ?", (vendor_id,)
            )
            # Build candidate lists once for three-tier matching
            all_llc_keys   = list(llc_site_map.keys())           # LLC-level keys
            all_ae_sites   = list(site_to_llc.keys()) if os.path.exists(ae_map_path) else []

            for assignment in v.get("site_assignments", []):
                # -- Three-tier resolution --------------------------------------
                # Tier 1 (exact): assignment exactly matches an Project Co
                resolved_llc = None
                match_note   = ""
                if assignment in llc_site_map:
                    resolved_llc = assignment
                    match_note   = "exact"
                else:
                    # Tier 2 + 3: fuzzy / LLM against Project Cos, then AE site names
                    import difflib
                    candidates = all_llc_keys + all_ae_sites
                    if candidates:
                        # Try resolve_site_name (exact->fuzzy->LLM)
                        matched = None
                        if _LLM_OK:
                            matched = _oh.resolve_site_name(assignment, candidates)
                        else:
                            # stdlib fuzzy only when LLM absent
                            best, ratio = None, 0.0
                            for c in candidates:
                                r = difflib.SequenceMatcher(None, assignment.lower(), c.lower()).ratio()
                                if r > ratio:
                                    ratio, best = r, c
                            if ratio >= 0.72:
                                matched = best

                        if matched in llc_site_map:
                            resolved_llc = matched
                            match_note   = f"fuzzy/LLM->LLC({matched})"
                        elif matched and matched in site_to_llc:
                            # It's an AE site name -- resolve to LLC then to site_id
                            resolved_llc = None  # handled below as AE site
                            assignment   = matched   # use corrected name
                            match_note   = f"fuzzy/LLM->AE_site({matched})"
                        else:
                            match_note = "unresolved"

                if resolved_llc:
                    # -- LLC-level assignment: cover all AE sites for that LLC --
                    for ae_site in llc_site_map.get(resolved_llc, []):
                        project_co = site_to_llc.get(ae_site) if all_ae_sites else resolved_llc
                        site_id  = llc_to_site_id.get(project_co)
                        if site_id:
                            conn.execute("""
                                INSERT INTO vendor_site_assignments (vendor_id, site_id, ae_site_name)
                                VALUES (?, ?, ?)
                                ON CONFLICT DO NOTHING
                            """, (vendor_id, site_id, ae_site))
                    if match_note != "exact":
                        print(f"    (!) site_assignment {assignment!r} -> LLC {resolved_llc!r} ({match_note})")
                else:
                    # -- Individual AE site name assignment --------------------
                    project_co = site_to_llc.get(assignment) if all_ae_sites else None
                    site_id  = llc_to_site_id.get(project_co) if project_co else None
                    conn.execute("""
                        INSERT INTO vendor_site_assignments (vendor_id, site_id, ae_site_name)
                        VALUES (?, ?, ?)
                        ON CONFLICT DO NOTHING
                    """, (vendor_id, site_id, assignment))
                    if match_note == "unresolved":
                        print(f"    (!) site_assignment {assignment!r} not matched to any LLC or AE site "
                              f"-- vendor may not be dispatched correctly")

        email_status = email if email else "(!) NO EMAIL"
        action = "[DRY]" if dry_run else "[OK]"
        print(f"  {action} {company:30s}  {email_status}")
        imported +=1

    if not dry_run:
        conn.commit()

    print(f"\n  -> {'Would import' if dry_run else 'Imported'} {imported} vendors.")
    if not dry_run:
        # Only warn about vendors explicitly listed in vendor-contacts.json with no email
        vc_names = [v.get("company_name", "") for v in vendors]
        placeholders = ",".join("?" * len(vc_names))
        no_email = conn.execute(
            f"SELECT company_name FROM vendor_contacts "
            f"WHERE (dispatch_email IS NULL OR dispatch_email = '') "
            f"AND company_name IN ({placeholders})",
            vc_names
        ).fetchall() if vc_names else []
        if no_email:
            print(f"  (!) {len(no_email)} vendors in vendor-contacts.json still need a dispatch_email:")
            for row in no_email:
                print(f"    - {row['company_name']}")

# -- Invoice scan helpers -------------------------------------------------------

def _extract_invoice_num(text):
    """Try to pull an invoice number from PDF text. Returns string or None."""
    patterns = [
        r'invoice\s*(?:#|no\.?|number)[:\s]*([A-Z0-9\-]{3,20})',
        r'inv\.?\s*(?:#|no\.?)[:\s]*([A-Z0-9\-]{3,20})',
        r'(?:^|\s)#([A-Z0-9]{4,15})(?:\s|$)',
        r'reference\s*(?:#|no\.?)[:\s]*([A-Z0-9\-]{3,20})',
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE | re.MULTILINE)
        if m:
            return m.group(1).strip()
    return None

def _extract_date(text):
    """Try to extract most relevant date from PDF text. Returns YYYY-MM-DD or None."""
    # Priority: labelled invoice date first
    labelled = [
        r'invoice\s+date[:\s]+(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})',
        r'date\s+of\s+invoice[:\s]+(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})',
        r'bill(?:ing)?\s+date[:\s]+(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})',
        r'(?:invoice\s+date|date)[:\s]+([A-Za-z]+ \d{1,2},? \d{4})',
        r'(?:invoice\s+date|date)[:\s]+(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4})',
    ]
    fmts_numeric = ["%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%m-%d-%y"]
    fmts_text    = ["%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y"]

    for pat in labelled:
        m = re.search(pat, text, re.IGNORECASE)
        if not m:
            continue
        raw = m.group(1).strip()
        for fmt in fmts_numeric + fmts_text:
            try:
                return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
            except ValueError:
                pass

    # Fallback: first bare date in document
    bare = re.search(r'(\d{1,2}[/\-]\d{1,2}[/\-]\d{4})', text)
    if bare:
        raw = bare.group(1).replace("-", "/")
        for fmt in fmts_numeric:
            try:
                return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
            except ValueError:
                pass
    return None

def _extract_amount(text):
    """Return the most likely total amount from PDF text, or 0.0."""
    # Prefer explicitly labelled totals
    patterns = [
        r'(?:total\s+amount\s+due|amount\s+due|total\s+due|invoice\s+total|grand\s+total)'
        r'[:\s$]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)',
        r'(?:^|\s)total[:\s$]+([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?)(?:\s|$)',
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE | re.MULTILINE)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
    return 0.0

def _classify_cost_type(vendor_name, pdf_text, config):
    """
    Classify cost_type from vendor name and PDF text using OM_CONFIG keywords.
    Returns one of the cost_types strings or 'Unknown'.
    """
    kw_map = config["paths"].get("classification_keywords", {})
    cost_types = config["paths"].get("cost_types", [])

    search_text = (vendor_name + " " + (pdf_text or "")).lower()

    # Direct vendor-name matches first (most reliable): the tenant's
    # vendor_type_map (core/om_vendor_types.py) — vendor names are config,
    # not code. It used to hardcode three of this tenant's vendors here.
    from core.om_vendor_types import cost_type_for_vendor
    direct = cost_type_for_vendor(config, vendor_name)
    if direct:
        return direct

    # Keyword map scan over vendor name + PDF text
    for cost_type, keywords in kw_map.items():
        if cost_type not in cost_types:
            continue
        if any(kw.lower() in search_text for kw in keywords):
            return cost_type

    # PDF text fallback — look for cost-type category names directly
    for ct in cost_types:
        if ct.lower() in search_text:
            return ct

    return "Unknown"

# -- Step 5: Scan Invoices for 2026+ PDFs (via storage provider) --------------------
def scan_invoice_folder(conn, config, site_map, dry_run=False, export_excel=False):
    """
    Scan Invoices/OM - * folders for 2026+ PDFs via the storage provider
    (GDrive API per config/storage.json, or local filesystem if backend=local).

    dry_run=True  : print what would be imported, no DB writes.
    export_excel=True : collect all records and dump to reports/invoice_scan_preview.xlsx
                        (implies no DB insert regardless of dry_run).
    """
    label = "-- Step 5: Scan Invoices for 2026+ PDFs"
    if export_excel:
        label += " [EXPORT ONLY — no DB insert]"
    print(f"\n{label} ---")

    # TODO: This scan uses direct filesystem access (os.listdir). It should be
    # refactored to use get_storage_provider() like fetch-new-invoices.py does.
    # For now, the path comes from config (a Drive-relative folder under the tenant root).
    base   = config["paths"].get("invoice_scan_base",    "Invoices")
    prefix = config["paths"].get("invoice_folder_prefix", "OM - ")

    if not os.path.exists(base):
        print(f"  (!) Invoices folder not accessible at {base}.")
        print("    Check config/storage.json backend settings and GDrive credentials.")
        print("    Or use --skip-scan flag.")
        return

    invoice_project_map = site_map.get("invoice_project_name_map", {})

    try:
        import pdfplumber
        _PDF_OK = True
    except ImportError:
        print("  (!) pdfplumber not installed — amount/date/invoice_num extraction disabled.")
        _PDF_OK = False

    records_preview = []   # collected for Excel export
    found     = 0
    imported  = 0
    skipped   = 0

    for folder_name in sorted(os.listdir(base)):
        if not folder_name.startswith(prefix):
            continue
        folder_path = os.path.join(base, folder_name)
        if not os.path.isdir(folder_path):
            continue

        # Parse "OM - [Project] - [Vendor]"
        parts = folder_name[len(prefix):].split(" - ", 1)
        if len(parts) < 2:
            print(f"  (!) Unexpected folder format: {folder_name}")
            continue

        project_part = parts[0].strip()
        vendor_part  = parts[1].strip()

        # Resolve Project Co
        project_co = None
        for k, v in invoice_project_map.items():
            if k.lower() in project_part.lower():
                project_co = v
                break
        if not project_co:
            project_co = project_part

        for filename in sorted(os.listdir(folder_path)):
            if not filename.lower().endswith(".pdf"):
                continue

            file_path  = os.path.join(folder_path, filename)
            mtime_year = datetime.fromtimestamp(os.path.getmtime(file_path)).year
            if mtime_year < 2026:
                continue

            found +=1

            # Skip already-imported (unless export mode, where we always collect)
            if not export_excel:
                existing = conn.execute(
                    "SELECT invoice_id FROM invoice_history WHERE pdf_path = ?",
                    (file_path,)
                ).fetchone()
                if existing:
                    skipped +=1
                    continue

            # --- Extract PDF text ---
            pdf_text = ""
            if _PDF_OK:
                try:
                    with pdfplumber.open(file_path) as pdf:
                        pdf_text = "\n".join(
                            p.extract_text() or "" for p in pdf.pages[:4]
                        )
                except Exception as e:
                    print(f"  [!] PDF read error: {filename}: {e}")

            # --- Derive fields ---
            mtime_date   = datetime.fromtimestamp(os.path.getmtime(file_path))
            invoice_date = _extract_date(pdf_text) or mtime_date.strftime("%Y-%m-%d")
            invoice_year = int(invoice_date[:4]) if invoice_date else mtime_year
            invoice_num  = _extract_invoice_num(pdf_text)
            amount_usd   = _extract_amount(pdf_text)
            cost_type    = _classify_cost_type(vendor_part, pdf_text, config)

            date_src  = "pdf"  if _extract_date(pdf_text) else "mtime"
            amt_src   = "pdf"  if amount_usd > 0           else "n/a"
            num_src   = "pdf"  if invoice_num               else "n/a"

            record = {
                "project_co":      project_co,
                "project_short": project_part,
                "vendor_name":   vendor_part,
                "invoice_num":   invoice_num,
                "invoice_date":  invoice_date,
                "year":          invoice_year,
                "amount_usd":    amount_usd,
                "cost_type":     cost_type,
                "notes":         f"pdf_scan | date_src={date_src} | amt_src={amt_src} | num_src={num_src}",
                "source":        "pdf_scan",
                "pdf_path":      file_path,
                # Extra preview-only columns
                "_folder":       folder_name,
                "_filename":     filename,
            }

            if export_excel or dry_run:
                records_preview.append(record)
                print(f"  {'[PREVIEW]':10s} {project_part[:20]:20s} | {vendor_part[:22]:22s} | "
                      f"${amount_usd:>9,.2f} | {cost_type:30s} | {invoice_date} | "
                      f"inv#={invoice_num or 'n/a'}")
                imported +=1
                continue

            # --- DB insert ---
            try:
                conn.execute("""
                    INSERT INTO invoice_history
                        (project_co, project_short, vendor_name, invoice_num, invoice_date,
                         year, amount_usd, cost_type, notes, source, pdf_path)
                    VALUES
                        (:project_co, :project_short, :vendor_name, :invoice_num, :invoice_date,
                         :year, :amount_usd, :cost_type, :notes, :source, :pdf_path)
                    ON CONFLICT(vendor_name, invoice_num, invoice_date) DO NOTHING
                """, record)
                imported +=1
            except Exception as e:
                print(f"  [X] {filename}: {e}")

    if not (dry_run or export_excel):
        conn.commit()

    print(f"\n  -> Found {found} new 2026+ PDFs | "
          f"Already in DB: {skipped} | "
          f"{'Would import / previewed' if (dry_run or export_excel) else 'Imported'}: {imported}")

    # --- Excel export ---
    if export_excel and records_preview:
        _dump_scan_to_excel(records_preview, config)

def _dump_scan_to_excel(records, config):
    """Write scan preview records to an Excel workbook for review."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        print("  [X] openpyxl not installed — cannot export Excel.")
        return

    reports_dir = os.path.join(PROJECT_ROOT,
                               config["paths"].get("reports_dir", "reports"))
    os.makedirs(reports_dir, exist_ok=True)
    out_path = os.path.join(reports_dir,
                            f"invoice_scan_preview_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "2026 Invoice Scan Preview"

    # Header style
    hdr_fill  = PatternFill("solid", fgColor="1F4E79")
    hdr_font  = Font(bold=True, color="FFFFFF", size=11)
    hdr_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    thin      = Side(style="thin", color="BFBFBF")
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    COLUMNS = [
        ("Folder",          "_folder",       40),
        ("Filename",        "_filename",     36),
        ("Project Short",   "project_short", 22),
        ("Project Co",        "project_co",      32),
        ("Vendor",          "vendor_name",   28),
        ("Invoice #",       "invoice_num",   16),
        ("Invoice Date",    "invoice_date",  14),
        ("Year",            "year",           8),
        ("Amount (USD)",    "amount_usd",    14),
        ("Cost Type",       "cost_type",     28),
        ("Notes",           "notes",         40),
        ("PDF Path",        "pdf_path",      60),
    ]

    # Write header
    ws.row_dimensions[1].height = 28
    for col_idx, (label, _, width) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=label)
        cell.font   = hdr_font
        cell.fill   = hdr_fill
        cell.alignment = hdr_align
        cell.border = cell_border
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # Alternating row fills
    fill_a = PatternFill("solid", fgColor="FFFFFF")
    fill_b = PatternFill("solid", fgColor="EBF3FB")

    # Flag colours
    fill_unknown = PatternFill("solid", fgColor="FFE699")   # yellow — cost_type Unknown
    fill_no_amt  = PatternFill("solid", fgColor="FCE4D6")   # orange — amount = 0
    fill_no_num  = PatternFill("solid", fgColor="F2F2F2")   # light grey — no invoice#

    unknown_count = 0
    no_amt_count  = 0
    no_num_count  = 0

    for row_idx, rec in enumerate(records, start=2):
        fill = fill_a if row_idx % 2 == 0 else fill_b

        # Row-level flags
        row_flag = None
        if rec.get("cost_type") == "Unknown":
            row_flag = fill_unknown
            unknown_count +=1
        elif rec.get("amount_usd", 0) == 0:
            row_flag = fill_no_amt
            no_amt_count +=1

        for col_idx, (_, key, _) in enumerate(COLUMNS, start=1):
            val = rec.get(key)
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.alignment = Alignment(vertical="center", wrap_text=False)
            cell.border    = cell_border

            # Amount column: currency format
            if key == "amount_usd":
                cell.number_format = '$#,##0.00'
                if val == 0:
                    cell.fill = fill_no_amt
                    continue

            # Invoice # column: flag if missing
            if key == "invoice_num" and not val:
                cell.fill = fill_no_num
                no_num_count +=1
                continue

            # Cost type column: yellow if Unknown
            if key == "cost_type" and val == "Unknown":
                cell.fill = fill_unknown
                continue

            cell.fill = row_flag if row_flag else fill

    # Freeze header row
    ws.freeze_panes = "A2"

    # Summary sheet
    ws2 = wb.create_sheet("Summary")
    ws2.column_dimensions["A"].width = 32
    ws2.column_dimensions["B"].width = 16

    summary_rows = [
        ("Total PDFs found",             len(records)),
        ("Cost type = Unknown",          unknown_count),
        ("Amount = $0.00 (not parsed)",  no_amt_count),
        ("Invoice # missing",            no_num_count),
        ("", ""),
        ("Legend", ""),
        ("Yellow row",  "Cost type Unknown — needs manual classification"),
        ("Orange cell", "Amount = $0.00 — could not parse from PDF"),
        ("Grey cell",   "Invoice # not found in PDF text"),
    ]
    for r_idx, (label, val) in enumerate(summary_rows, start=1):
        ws2.cell(row=r_idx, column=1, value=label).font = Font(bold=(val == ""))
        ws2.cell(row=r_idx, column=2, value=val)

    wb.save(out_path)
    print(f"\n  [Excel] Preview saved → {out_path}")
    print("  Review and correct Cost Type / Amount / Invoice # before running --refresh-invoices")

# -- Print summary -------------------------------------------------------------
def print_summary(conn):
    print("\n-- Database Summary -----------------------------------------------")
    tables = ["site_registry", "inverter_registry", "vendor_contacts",
              "invoice_history", "incident_tracker"]
    for t in tables:
        count = conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
        print(f"  {t:30s}: {count} rows")

    # Invoice history by year
    print("\n  Invoice history by year:")
    for row in conn.execute(
            "SELECT year, COUNT(*) AS cnt, SUM(amount_usd) AS total FROM invoice_history "
            "GROUP BY year ORDER BY year"):
        print(f"    {row['year']}: {row['cnt']} invoices, ${row['total']:,.2f}")

    # Inverters with unknown kW
    unknown_kw = conn.execute(
        "SELECT ae_site_name, ae_inverter_name FROM inverter_registry "
        "WHERE rated_kw IS NULL ORDER BY ae_site_name"
    ).fetchall()
    if unknown_kw:
        print(f"\n  (!) {len(unknown_kw)} inverters with unknown kW (need manual update):")
        for row in unknown_kw[:10]:
            print(f"    {row['ae_site_name']} -- {row['ae_inverter_name']}")
        if len(unknown_kw) > 10:
            print(f"    ... and {len(unknown_kw) - 10} more")

    # PPA rates needing update
    zero_rates = conn.execute(
        "SELECT project_co FROM site_registry WHERE ppa_rate_per_kwh = 0 OR ppa_rate_per_kwh IS NULL"
    ).fetchall()
    if zero_rates:
        print(f"\n  (!) PPA rates not set for {len(zero_rates)} LLCs -- update om-config.json:")
        for row in zero_rates:
            print(f"    {row['project_co']}")

    # Vendors needing email (vendor_contacts table only contains vendor-contacts.json entries)
    no_email = conn.execute(
        "SELECT company_name FROM vendor_contacts WHERE dispatch_email IS NULL OR dispatch_email = ''"
    ).fetchall()
    if no_email:
        print(f"\n  (!) {len(no_email)} vendor(s) in vendor-contacts.json have no dispatch_email:")
        for row in no_email:
            print(f"    {row['company_name']}")

# -- Main ----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description=f"{COMPANY_NAME} O&M Manager -- Database Setup")
    parser.add_argument("--refresh-invoices", action="store_true",
                        help="Re-scan Invoices for new 2026+ PDFs only (skip registry rebuild)")
    parser.add_argument("--export-excel", action="store_true",
                        help="Scan Invoices and dump preview to Excel -- NO DB insert (use for review)")
    parser.add_argument("--rebuild-registry", action="store_true",
                        help="Rebuild inverter registry from CF Excel only")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be imported without writing to DB")
    parser.add_argument("--skip-scan", action="store_true",
                        help="Skip invoice scan -- use if GDrive not accessible")
    parser.add_argument("--refresh-vendors", action="store_true",
                        help="Import/update vendor contacts from vendor-contacts.json only")
    args = parser.parse_args()

    print("=" * 60)
    print(f"  {COMPANY_NAME} O&M Manager -- Database Setup")
    if args.dry_run:
        print("  (!)  DRY RUN MODE -- no changes will be written")
    print("=" * 60)

    config   = load_config()
    site_map = load_site_map()

    # Open DB via /tmp copy to avoid SQLite disk I/O errors on Windows mount
    conn = open_db()

    try:
        if args.refresh_vendors:
            refresh_vendor_contacts(conn, config, dry_run=args.dry_run)
        elif args.rebuild_registry:
            print("\n[Step 1] Rebuilding inverter registry from CF Excel...")
            build_inverter_registry(conn, config, site_map, dry_run=args.dry_run)
            print("\n[Step 2] Enriching inverter kW from Hardware Config CSV...")
            enrich_from_hardware_config(conn, config, site_map, dry_run=args.dry_run)
        elif args.export_excel:
            print("\n[Invoice export] Scanning Invoices -- preview only, no DB insert...")
            scan_invoice_folder(conn, config, site_map, dry_run=False, export_excel=True)
        elif args.refresh_invoices:
            print("\n[Invoice refresh] Re-scanning Invoices for new files...")
            scan_invoice_folder(conn, config, site_map, dry_run=args.dry_run, export_excel=False)
        else:
            # Full setup
            print("\n[Step 1] Populating site registry from om-config.json...")
            populate_site_registry(conn, site_map, dry_run=args.dry_run)

            print("\n[Step 2] Building inverter registry from CF Excel...")
            build_inverter_registry(conn, config, site_map, dry_run=args.dry_run)

            print("\n[Step 2b] Enriching inverter kW from Hardware Config CSV...")
            enrich_from_hardware_config(conn, config, site_map, dry_run=args.dry_run)

            print("\n[Step 3] Importing historical invoice Excel...")
            import_invoice_excel(conn, config, site_map, dry_run=args.dry_run)

            if not args.skip_scan:
                print("\n[Step 4] Scanning Invoices folder for individual PDFs...")
                scan_invoice_folder(conn, config, site_map, dry_run=args.dry_run)

            print("\n[Step 5] Seeding vendor contacts from invoice history...")
            seed_vendors_from_history(conn, dry_run=args.dry_run)

            print("\n[Step 6] Importing vendor-contacts.json...")
            refresh_vendor_contacts(conn, config, dry_run=args.dry_run)

        # --export-excel never writes to DB
        if not args.dry_run and not args.export_excel:
            save_db(conn)

        # Skip DB summary if we never touched the DB
        if not args.export_excel:
            print("\n[Summary]")
            print_summary(conn)

    finally:
        conn.close()

if __name__ == "__main__":
    main()