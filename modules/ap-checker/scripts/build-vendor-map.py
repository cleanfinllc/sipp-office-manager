"""
build_vendor_map.py - Scan the configured invoices folder, identify vendors using Ollama,
deduplicate across projects, and export a comprehensive vendor map.

WHAT IT DOES
────────────
Phase 1 — Per-folder analysis:
  For each subfolder under the invoices root (excluding Inbox), sample up to 2 PDF files,
  extract text with pdfplumber, and ask Ollama to identify the vendor name, project/LLC,
  and functional category (Legal, OM, Insurance, Engineering, Finance, etc.).

Phase 2 — Deduplication:
  The same vendor often has a folder per project (Summit Engineering appears in 6 folders).
  Ollama reviews all extracted vendor names as a group and groups aliases of the same company.

OUTPUTS
───────
  data/vendor_map_raw.csv      — one row per scanned folder (Ollama's raw output)
  data/vendor_map_deduped.csv  — one row per unique vendor (review and edit this)
  vendor-map.json              — regenerated from vendor_map_deduped.csv

USAGE
─────
  # Full scan (first run or re-scan everything)
  python scripts/build_vendor_map.py

  # Skip Phase 1 if vendor_map_raw.csv already exists, jump straight to dedup+export
  python scripts/build_vendor_map.py --skip-scan

  # Scan a single folder to test
  python scripts/build_vendor_map.py --folder "CHANGE_ME - VendorFolderName"

  # After editing vendor_map_deduped.csv, regenerate vendor-map.json and Inbox folders
  python scripts/build_vendor_map.py --from-csv data/vendor_map_deduped.csv
"""

import argparse
import csv
import json
import structlog
import re
import sys
from datetime import datetime
from pathlib import Path

import pdfplumber

logger = structlog.get_logger(__name__)

# ── Paths ─────────────────────────────────────────────────────────────────────

SCRIPTS_DIR  = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPTS_DIR.parent
REPO_ROOT    = PROJECT_ROOT.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from core.gemini_helper import call_gemini_json  # noqa: E402
from core.config_loader import module_config_path  # noqa: E402
from core.prompts import render  # noqa: E402

# Tenant copies live in config/local/modules/ap-checker/; the in-module paths are
# only a fallback and do not exist in this repo. Opening them directly is a
# FileNotFoundError, not a placeholder read.
CONFIG_PATH  = module_config_path("ap-checker", "ap-config.json")
DATA_DIR     = PROJECT_ROOT / "data"
RAW_CSV      = DATA_DIR / "vendor_map_raw.csv"
DEDUPED_CSV  = DATA_DIR / "vendor_map_deduped.csv"
VENDOR_MAP   = module_config_path("ap-checker", "vendor-map.json")

RAW_CSV_FIELDS = [
    "folder_name", "vendor_name", "canonical_vendor",
    "project", "related_llc", "function_category",
    "pdf_sample", "pdf_text_snippet", "llm_raw", "error",
]

DEDUPED_CSV_FIELDS = [
    "inbox_folder",          # ← name used for Invoices/Inbox/[this]\
    "vendor_display_name",   # full / official company name
    "function_category",     # Legal | OM | Insurance | Engineering | Finance | Development | General
    "source_folders",        # pipe-separated list of Invoices folders that map to this vendor
    "related_projects",      # pipe-separated LLC/project names
    "vendor_aliases",        # pipe-separated all name variations seen
    "notes",
]

# ── PDF sampling ──────────────────────────────────────────────────────────────

def sample_pdfs(folder_path: Path, max_files: int = 2) -> list[Path]:
    """Return up to max_files PDF paths from a folder, preferring smaller files."""
    pdfs = sorted(folder_path.glob("*.pdf"), key=lambda p: p.stat().st_size)
    return pdfs[:max_files]

def extract_pdf_text(pdf_path: Path, max_chars: int = 3000) -> str:
    """Extract text from PDF, capped at max_chars. Returns '' on failure."""
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            text = ""
            for page in pdf.pages[:4]:
                t = page.extract_text() or ""
                text += t + "\n"
                if len(text) >= max_chars:
                    break
        return text.strip()[:max_chars]
    except Exception as exc:
        logger.debug("pdfplumber failed on %s: %s", pdf_path.name, exc)
        return ""

# ── Gemini calls ──────────────────────────────────────────────────────────────

# Gemini is used only to confirm function_category and related_llc — NOT vendor name.
# Vendor name is always extracted from the folder name via heuristic (more reliable).
# The instructions are tracked config: config/prompts/ap_vendor_map_folder*.md.

def _call_gemini_for_folder(folder_name: str, vendor_name: str, pdf_text: str,
                             llcs: str) -> dict | None:
    """Call Gemini to classify a folder's function category and related LLC."""
    user = render("ap_vendor_map_folder", folder_name=folder_name,
                  vendor_name=vendor_name, pdf_text=pdf_text, llcs=llcs)
    return call_gemini_json(render("ap_vendor_map_folder_system"), user)

# ── Phase 1: Per-folder analysis ──────────────────────────────────────────────

def analyze_folder(folder_path: Path, config: dict) -> dict:
    """Analyze one folder and return a raw row dict."""
    folder_name = folder_path.name
    row = {f: "" for f in RAW_CSV_FIELDS}
    row["folder_name"] = folder_name

    # Vendor name comes from the folder name — always reliable.
    # For OM - [Project] - [Vendor]: vendor is the 3rd segment.
    # For [Prefix] - [Vendor]: vendor is the 2nd segment.
    # For standalone names: vendor is the whole folder name.
    heuristic_vendor = _heuristic_vendor(folder_name)
    row["vendor_name"] = heuristic_vendor
    row["canonical_vendor"] = heuristic_vendor

    # Category and LLC can often be inferred from the folder prefix without Ollama.
    heuristic_cat = _heuristic_category(folder_name)
    heuristic_llc = _heuristic_llc(folder_name, config)
    if heuristic_cat:
        row["function_category"] = heuristic_cat
    if heuristic_llc:
        row["related_llc"] = heuristic_llc
        row["project"] = heuristic_llc

    # Only call Gemini when category or LLC is still unknown.
    if not heuristic_cat or not heuristic_llc:
        pdfs = sample_pdfs(folder_path)
        if pdfs:
            pdf_path = pdfs[0]
            row["pdf_sample"] = pdf_path.name
            pdf_text = extract_pdf_text(pdf_path)
            row["pdf_text_snippet"] = pdf_text[:200].replace("\n", " ")
        else:
            pdf_text = ""
            row["error"] = "No PDF files found in folder"

        llcs = "\n".join(f"  - {llc}" for llc in config.get("llcs", []))
        parsed = _call_gemini_for_folder(folder_name, heuristic_vendor, pdf_text or "(none)", llcs)
        row["llm_raw"] = json.dumps(parsed)[:500] if parsed else ""

        if parsed:
            if not heuristic_cat:
                row["function_category"] = parsed.get("function_category", "General")
            if not heuristic_llc:
                llc_val = parsed.get("related_llc") or ""
                row["related_llc"] = llc_val
                row["project"] = llc_val
        else:
            row["error"] = (row.get("error") or "") + " Gemini returned no response"

    if not row.get("function_category"):
        row["function_category"] = "General"

    logger.info("  + %-45s -> vendor: %s (%s)",
                folder_name, row["vendor_name"], row["function_category"])
    return row

def _heuristic_vendor(folder_name: str) -> str:
    """
    Extract vendor from folder name.

    Patterns:
      OM - [Project] - [Vendor]        -> [Vendor]   (3+ parts starting with OM)
      [Project] - [Project] - [Vendor] -> [Vendor]   (3+ parts not starting with OM)
      [Prefix] - [Vendor]              -> [Vendor]   (2 parts)
      [Vendor only]                    -> folder_name
    """
    # Normalise separators: " - " and "-" (without spaces, e.g. "Project -DG")
    normalised = re.sub(r"\s*-\s*", " - ", folder_name)
    parts = [p.strip() for p in normalised.split(" - ") if p.strip()]

    if len(parts) >= 3 and parts[0].upper() == "OM":
        # OM - [Project] - [Vendor] or OM - [Project] - [Vendor] - [Description]
        # Vendor is always the 3rd segment regardless of how many follow.
        return parts[2]
    if len(parts) >= 2:
        # [Prefix/Project] - [Vendor] or [Project] - [Vendor] - [Description]
        # Vendor is always the 2nd segment.
        return parts[1]
    return folder_name

# Folder-name fragments that settle a category without asking the model. Only
# generic words live here: a firm's name is tenant data, so a tenant adds its
# own under ap-config ``folder_category_keywords`` ({"Insurance": ["<firm>"]}).
_CATEGORY_KEYWORDS = {
    "Insurance":   ["insurance", "builders risk"],
    "Finance":     ["bank", "yourcompany", "capital call"],
    "Accounting":  ["tax prep"],
    "Development": ["title", "fidelity national", "first american"],
}


def _category_keywords() -> dict[str, list[str]]:
    """Built-in keywords plus the tenant's, in the built-in order."""
    try:
        extra = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get(
            "folder_category_keywords") or {}
    except (OSError, ValueError):
        extra = {}
    merged = {cat: list(words) for cat, words in _CATEGORY_KEYWORDS.items()}
    for cat, words in extra.items():
        if isinstance(words, list):
            merged.setdefault(cat, []).extend(
                str(w).lower() for w in words if str(w).strip() and "CHANGE_ME" not in str(w))
    return merged


def _heuristic_category(folder_name: str) -> str | None:
    """
    Return function category if obviously determinable from folder name, else None.
    None means Ollama should be consulted.
    """
    normalised = re.sub(r"\s*-\s*", " - ", folder_name)
    parts = [p.strip() for p in normalised.split(" - ") if p.strip()]
    prefix = parts[0].lower() if parts else ""

    if prefix == "om":
        return "OM"
    if prefix == "legal":
        return "Legal"

    folder_lower = folder_name.lower()
    for category, keywords in _category_keywords().items():
        if any(k in folder_lower for k in keywords):
            return category

    return None  # Unknown — ask Ollama

def _heuristic_llc(folder_name: str, config: dict) -> str | None:
    """
    Infer related LLC from the project segment of the folder name using llc_aliases.
    Returns None when the folder applies to all LLCs (e.g. Legal, Finance).
    """
    normalised = re.sub(r"\s*-\s*", " - ", folder_name)
    parts = [p.strip() for p in normalised.split(" - ") if p.strip()]
    prefix = parts[0].upper() if parts else ""

    # Legal and Finance folders typically span all LLCs
    if prefix in ("LEGAL",):
        return None

    if len(parts) >= 3 and prefix == "OM":
        project_hint = parts[1]
    elif len(parts) == 2:
        project_hint = parts[0]
    else:
        return None

    llc_aliases = config.get("llc_aliases", {})
    # Sort by length descending so longer/more-specific aliases match first
    for alias, llc in sorted(llc_aliases.items(), key=lambda x: -len(x[0])):
        if alias.lower() in project_hint.lower():
            return llc
    return None

# ── Phase 2: Deduplication ────────────────────────────────────────────────────

def deduplicate_vendors(raw_rows: list[dict], config: dict) -> list[dict]:
    """
    Group vendor rows by fuzzy name similarity using rapidfuzz.

    Same vendor appears once per project folder (e.g. Heliodyne x8, Summit Engineering x6).
    We group by token_sort_ratio >= 82 to merge those into one Inbox entry while keeping
    genuinely different vendors separate.
    """
    try:
        from rapidfuzz import fuzz
    except ImportError:
        logger.error("rapidfuzz not installed — install it with: pip install rapidfuzz")
        return [_row_to_deduped_singleton(r) for r in raw_rows]

    vendors = [r["vendor_name"] or _heuristic_vendor(r["folder_name"]) for r in raw_rows]

    # Normalised names for matching: strip legal suffixes and lower-case.
    def _normalise(v: str) -> str:
        v = re.sub(
            r"\s*(LLC|Inc\.?|LLP|Corp\.?|L\.L\.C\.?|Pvt\.?\s*Ltd\.?|Energy|Solar|&\s*Co\.?)\s*$",
            "", v, flags=re.IGNORECASE,
        ).strip().lower()
        return v

    normalised = [_normalise(v) for v in vendors]
    used = [False] * len(raw_rows)
    groups = []

    for i, (v_i, row_i) in enumerate(zip(vendors, raw_rows)):
        if used[i]:
            continue
        group_rows = [row_i]
        used[i] = True

        for j, (v_j, row_j) in enumerate(zip(vendors, raw_rows)):
            if used[j] or i == j:
                continue
            # Use normalised names to merge e.g. "Harbor" / "Harbor Energy",
            # "Summit" / "Summit Engineering", "Also Energy" / "AlsoEnergy"
            score = fuzz.token_sort_ratio(normalised[i], normalised[j])
            if score >= 80:
                group_rows.append(row_j)
                used[j] = True

        group_vendors = [r["vendor_name"] or _heuristic_vendor(r["folder_name"])
                         for r in group_rows]
        canonical_vendor = _pick_canonical_vendor(group_vendors)
        canonical = _safe_folder_name(canonical_vendor)

        source_folders = [r["folder_name"] for r in group_rows]

        related_projects = set()
        for r in group_rows:
            llc = r.get("related_llc") or r.get("project") or ""
            if llc:
                related_projects.add(llc)

        function_cat = _pick_function_category(group_rows)

        groups.append({
            "inbox_folder":        canonical,
            "vendor_display_name": canonical_vendor,
            "function_category":   function_cat,
            "source_folders":      "|".join(source_folders),
            "related_projects":    "|".join(sorted(related_projects)),
            "vendor_aliases":      "|".join(sorted(set(group_vendors))),
            "notes":               "grouped x%d" % len(group_rows) if len(group_rows) > 1 else "",
        })

    logger.info("Phase 2 complete: %d unique vendors from %d folders", len(groups), len(raw_rows))
    return groups

def _pick_canonical_vendor(vendors: list[str]) -> str:
    """
    Pick the cleanest, most concise vendor name from a group of aliases.
    Prefers the shortest name after stripping legal suffixes (LLC, Inc, etc.).
    """
    def stripped(v: str) -> str:
        return re.sub(
            r"\s*(LLC|Inc\.?|LLP|Corp\.?|L\.L\.C\.?|Pvt\.?\s*Ltd\.?|&\s*Co\.?)\s*$",
            "", v, flags=re.IGNORECASE,
        ).strip()

    candidates = [v for v in vendors if len(v.strip()) > 2]
    if not candidates:
        return vendors[0]
    return min(candidates, key=lambda v: len(stripped(v)))

def _pick_function_category(rows: list[dict]) -> str:
    """Pick the most specific function category across a group of rows."""
    priority = ["Legal", "Insurance", "Accounting", "Finance", "Engineering",
                "Development", "OM", "General"]
    cats = {(r.get("function_category") or "General") for r in rows}
    for cat in priority:
        if cat in cats:
            return cat
    return "General"

def _row_to_deduped_singleton(row: dict) -> dict:
    vendor = row["vendor_name"] or _heuristic_vendor(row["folder_name"])
    return {
        "inbox_folder":        _safe_folder_name(vendor),
        "vendor_display_name": vendor,
        "function_category":   row.get("function_category", "General"),
        "source_folders":      row["folder_name"],
        "related_projects":    row.get("related_llc", "") or row.get("project", ""),
        "vendor_aliases":      vendor,
        "notes":               "",
    }

def _safe_folder_name(name: str) -> str:
    """Remove characters that are unsafe in Windows folder names."""
    safe = re.sub(r'[<>:"/\\|?*]', "", str(name)).strip()
    safe = re.sub(r"\s+", " ", safe)
    return safe[:80]

# ── CSV I/O ───────────────────────────────────────────────────────────────────

def write_csv(path: Path, rows: list[dict], fieldnames: list[str]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    logger.info("Wrote %d rows -> %s", len(rows), path)

def read_csv(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))

# ── vendor-map.json generation ────────────────────────────────────────────────

def generate_vendor_map_json(deduped_rows: list[dict], invoices_root: Path):
    """
    Build vendor-map.json from the deduped CSV.

    Each alias (lowercase) maps to its source folder (which is the permanent filed folder).
    When an incoming invoice's vendor name matches an alias, it gets routed to the source_folder.

    Note: There may be multiple source_folders for one vendor (e.g., a vendor that works
    across multiple projects has one folder per project). In that case,
    the routing is ambiguous and gets set to null — Ollama's LLC detection (step 2) will
    refine it. The user can also manually set an explicit mapping in vendor-map.json after
    reviewing the CSV.
    """
    vendor_map = {}
    notes = []

    for row in deduped_rows:
        inbox_folder = row["inbox_folder"]
        source_folders = [s.strip() for s in row["source_folders"].split("|") if s.strip()]
        aliases_raw = [a.strip() for a in row["vendor_aliases"].split("|") if a.strip()]

        # All aliases (including the inbox_folder name itself)
        all_aliases = set(aliases_raw) | {inbox_folder, row.get("vendor_display_name", "")}
        all_aliases = {a for a in all_aliases if a}

        # Determine the filed folder value
        # If there's only one source folder, that's the definitive filing destination.
        # If multiple, set to null — routing must be refined by LLC context.
        if len(source_folders) == 1:
            filed_folder = source_folders[0]
        else:
            filed_folder = None
            notes.append(
                f"# '{inbox_folder}' maps to {len(source_folders)} folders — "
                f"routing by LLC needed: {source_folders}"
            )

        for alias in sorted(all_aliases):
            key = alias.lower().strip()
            if key:
                vendor_map[key] = filed_folder

    output = {
        "_comment": (
            "Auto-generated by build_vendor_map.py on "
            + datetime.now().strftime("%Y-%m-%d %H:%M")
            + ". Edit carefully — keys are lowercase, values are exact invoices folder names."
        ),
        "_instructions": [
            "Keys: lowercase vendor name or alias",
            "Values: exact invoices subfolder name for FILING (not Inbox)",
            "Set value to null when one vendor maps to multiple project folders (routing by LLC needed)",
            "Run build_vendor_map.py --from-csv data/vendor_map_deduped.csv to regenerate after editing the CSV",
        ],
        "_multi_folder_notes": notes,
        "vendor_map": dict(sorted(vendor_map.items())),
    }

    with open(VENDOR_MAP, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)

    logger.info("Wrote vendor-map.json (%d alias entries)", len(vendor_map))

# ── Inbox folder creation ─────────────────────────────────────────────────────

def create_inbox_folders(deduped_rows: list[dict], inbox_root: Path, dry_run: bool = False):
    """Create <inbox_root>/<inbox_folder>/ for each unique vendor."""
    created = 0
    skipped = 0

    for row in sorted(deduped_rows, key=lambda r: r["inbox_folder"].lower()):
        folder_name = row["inbox_folder"]
        if not folder_name:
            continue
        target = inbox_root / folder_name
        if target.exists():
            logger.debug("  Already exists: %s", target)
            skipped += 1
        else:
            if dry_run:
                logger.info("[DRY RUN] Would create: %s", target)
            else:
                target.mkdir(parents=True, exist_ok=True)
                logger.info("  Created: %s", target)
            created += 1

    logger.info("Inbox folders: %d created, %d already existed", created, skipped)

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Build comprehensive vendor map by scanning the invoices folder with Ollama"
    )
    parser.add_argument("--skip-scan",   action="store_true",
                        help="Skip Phase 1 if vendor_map_raw.csv already exists")
    parser.add_argument("--folder",      metavar="NAME",
                        help="Analyze only this one folder (for testing)")
    parser.add_argument("--from-csv",    metavar="PATH",
                        help="Skip Phase 1+2, regenerate outputs from an existing deduped CSV")
    parser.add_argument("--no-inbox",    action="store_true",
                        help="Don't create Inbox subfolders (CSV + JSON only)")
    parser.add_argument("--dry-run",     action="store_true",
                        help="Preview folder creation; don't write any files")
    parser.add_argument("--config",      default=str(CONFIG_PATH))
    args = parser.parse_args()

    with open(args.config) as f:
        config = json.load(f)

    invoices_root = Path(config["paths"]["invoices_root"])
    inbox_root    = Path(config["paths"]["inbox_folder"])

    # ── Mode: regenerate from existing deduped CSV ─────────────────────────
    if args.from_csv:
        logger.info("Loading deduped CSV from: %s", args.from_csv)
        deduped_rows = read_csv(Path(args.from_csv))
        logger.info("Loaded %d vendor entries", len(deduped_rows))
        if not args.dry_run:
            generate_vendor_map_json(deduped_rows, invoices_root)
        if not args.no_inbox:
            create_inbox_folders(deduped_rows, inbox_root, dry_run=args.dry_run)
        print(f"\n✅ Done. {len(deduped_rows)} vendors processed.\n")
        return

    # ── Phase 1: Scan all folders ──────────────────────────────────────────
    raw_rows: list[dict] = []

    if args.skip_scan and RAW_CSV.exists():
        logger.info("--skip-scan: loading existing %s", RAW_CSV)
        raw_rows = read_csv(RAW_CSV)
        # Always recompute vendor_name from the folder name — the heuristic is authoritative
        # and may have been improved since the CSV was written.
        for row in raw_rows:
            row["vendor_name"] = _heuristic_vendor(row["folder_name"])
            if not row.get("function_category"):
                cat = _heuristic_category(row["folder_name"])
                row["function_category"] = cat or "General"
        logger.info("Loaded %d raw rows (vendor names recomputed from folder names)", len(raw_rows))

    else:
        if not invoices_root.exists():
            logger.error("Invoices root not found: %s", invoices_root)
            sys.exit(1)

        # Get folders to scan
        if args.folder:
            folders = [invoices_root / args.folder]
            if not folders[0].exists():
                logger.error("Folder not found: %s", folders[0])
                sys.exit(1)
        else:
            folders = sorted(
                [d for d in invoices_root.iterdir()
                 if d.is_dir() and d.name.lower() != "inbox"],
                key=lambda d: d.name.lower()
            )

        logger.info("Phase 1: scanning %d folders in %s", len(folders), invoices_root)
        print(f"\n{'-'*60}")
        print(f"Phase 1 - Analyzing {len(folders)} folders with Gemini")
        print(f"{'-'*60}\n")

        for i, folder in enumerate(folders, 1):
            print(f"[{i:>2}/{len(folders)}] {folder.name}")
            row = analyze_folder(folder, config)
            raw_rows.append(row)

        if not args.dry_run:
            write_csv(RAW_CSV, raw_rows, RAW_CSV_FIELDS)
            print(f"\nPhase 1 complete - raw results in: {RAW_CSV}\n")
        else:
            print(f"\n[DRY RUN] Would write: {RAW_CSV}\n")

    if args.folder:
        # Single-folder test mode - just show the result
        if raw_rows:
            print("\nResult:")
            for k, v in raw_rows[0].items():
                if k not in ("ollama_raw", "pdf_text_snippet"):
                    print(f"  {k}: {v}")
        return

    # Phase 2: Deduplication
    print(f"\n{'-'*60}")
    print("Phase 2 - Deduplicating vendors")
    print(f"{'-'*60}\n")

    deduped_rows = deduplicate_vendors(raw_rows, config)

    # Sort by inbox_folder name
    deduped_rows.sort(key=lambda r: r["inbox_folder"].lower())

    if not args.dry_run:
        write_csv(DEDUPED_CSV, deduped_rows, DEDUPED_CSV_FIELDS)
    else:
        print(f"[DRY RUN] Would write: {DEDUPED_CSV}")

    # Generate vendor-map.json
    print(f"\n{'-'*60}")
    print("Generating vendor-map.json")
    print(f"{'-'*60}\n")

    if not args.dry_run:
        generate_vendor_map_json(deduped_rows, invoices_root)
    else:
        print(f"[DRY RUN] Would write: {VENDOR_MAP}")

    # Create Inbox folders
    if not args.no_inbox:
        print(f"\n{'-'*60}")
        print(f"Creating Inbox subfolders under: {inbox_root}")
        print(f"{'-'*60}\n")
        create_inbox_folders(deduped_rows, inbox_root, dry_run=args.dry_run)

    # Summary
    print(f"\n{'='*60}")
    print("SUMMARY")
    print(f"{'='*60}")
    print(f"  Folders scanned:       {len(raw_rows)}")
    print(f"  Unique vendors found:  {len(deduped_rows)}")
    if not args.dry_run:
        print(f"  Raw CSV:               {RAW_CSV}")
        print(f"  Deduped CSV (review):  {DEDUPED_CSV}")
        print(f"  vendor-map.json:       {VENDOR_MAP}")
    print()
    print("NEXT STEPS")
    print("  1. Review and edit:  data/vendor_map_deduped.csv")
    print("     - Correct any vendor names or function categories")
    print("     - Remove rows you don't want Inbox folders for")
    print("  2. After editing, regenerate outputs:")
    print("     python scripts/build_vendor_map.py --from-csv data/vendor_map_deduped.csv")
    print()

    # Print the deduped vendor table
    print(f"{'-'*60}")
    print(f"{'Inbox Folder':<35} {'Function':<15} {'Source Folders'}")
    print(f"{'-'*60}")
    for row in deduped_rows:
        folders_short = row["source_folders"].replace("|", ", ")
        if len(folders_short) > 40:
            folders_short = folders_short[:37] + "..."
        print(f"  {row['inbox_folder']:<33} {row['function_category']:<15} {folders_short}")
    print()

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
