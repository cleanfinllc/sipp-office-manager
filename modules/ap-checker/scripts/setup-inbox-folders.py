"""
setup_inbox_folders.py — Create Invoices/Inbox/[vendor]/ folders from the deduped CSV.

This is a lightweight standalone script that reads data/vendor_map_deduped.csv
(produced by build_vendor_map.py) and creates one Inbox subfolder per unique vendor.

Run after reviewing and approving the CSV:
    python scripts/setup_inbox_folders.py

Options:
    --dry-run       List folders that would be created without creating them
    --csv PATH      Use a specific CSV file (default: data/vendor_map_deduped.csv)
    --report        Print current Inbox folder status and exit
"""

import argparse
import csv
import json
import structlog
import sys
from pathlib import Path

logger = structlog.get_logger(__name__)

SCRIPTS_DIR  = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPTS_DIR.parent
REPO_ROOT    = PROJECT_ROOT.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from core.config_loader import module_config_path  # noqa: E402

# config/local/modules/ap-checker/ holds the real file; the in-module path
# is only a fallback and does not exist here.
CONFIG_PATH  = module_config_path("ap-checker", "ap-config.json")
DEFAULT_CSV  = PROJECT_ROOT / "data" / "vendor_map_deduped.csv"

def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return json.load(f)

def read_deduped_csv(csv_path: Path) -> list[dict]:
    if not csv_path.exists():
        logger.error("CSV not found: %s", csv_path)
        logger.error("Run build_vendor_map.py first to generate it.")
        sys.exit(1)
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows

def get_inbox_state(inbox_root: Path) -> dict[str, bool]:
    """Return {folder_name: exists} for all expected vs. actual Inbox subfolders."""
    if not inbox_root.exists():
        return {}
    return {d.name: True for d in inbox_root.iterdir() if d.is_dir()}

def setup_inbox_folders(
    rows: list[dict],
    inbox_root: Path,
    dry_run: bool = False,
) -> tuple[int, int, int]:
    """
    Create one Inbox subfolder per unique vendor row.
    Returns (created, already_existed, skipped_empty_name).
    """
    created = 0
    existed = 0
    skipped = 0

    seen_folders: set[str] = set()

    for row in rows:
        name = (row.get("inbox_folder") or "").strip()
        if not name:
            skipped += 1
            continue

        # Prevent duplicates in the CSV itself
        if name.lower() in seen_folders:
            logger.debug("Duplicate inbox_folder in CSV, skipping: %s", name)
            skipped += 1
            continue
        seen_folders.add(name.lower())

        target = inbox_root / name

        if target.exists():
            logger.debug("  Exists:  %s", name)
            existed += 1
        else:
            if dry_run:
                print(f"  [DRY RUN] Would create: {target}")
            else:
                try:
                    target.mkdir(parents=True, exist_ok=True)
                    logger.info("  Created: %s", target)
                except Exception as exc:
                    logger.error("  Failed to create %s: %s", target, exc)
                    skipped += 1
                    continue
            created += 1

    return created, existed, skipped

def print_report(rows: list[dict], inbox_root: Path):
    """Show which vendors have Inbox folders and which don't."""
    actual = get_inbox_state(inbox_root)
    expected = {(r.get("inbox_folder") or "").strip() for r in rows if r.get("inbox_folder")}

    print(f"\n{'─'*70}")
    print(f"  Inbox folder status — {inbox_root}")
    print(f"{'─'*70}")
    print(f"  {'Folder':<40} {'Status':<12} {'Function'}")
    print(f"  {'─'*40} {'─'*12} {'─'*15}")

    # From CSV (expected)
    for row in sorted(rows, key=lambda r: (r.get("inbox_folder") or "").lower()):
        name = (row.get("inbox_folder") or "").strip()
        if not name:
            continue
        status = "✅ exists" if name in actual else "❌ missing"
        func   = row.get("function_category", "")
        print(f"  {name:<40} {status:<12} {func}")

    # Folders in Inbox not in CSV (orphans)
    orphans = set(actual.keys()) - expected
    if orphans:
        print("\n  Inbox folders not in CSV (manual / orphaned):")
        for o in sorted(orphans):
            print(f"    ⚠️  {o}")

    summary_expected = len(expected)
    summary_exists   = sum(1 for n in expected if n in actual)
    summary_orphans  = len(orphans)

    print(f"\n  Total expected: {summary_expected}  |  Exist: {summary_exists}  "
          f"|  Missing: {summary_expected - summary_exists}  |  Orphaned: {summary_orphans}")
    print()

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Create inbox subfolders from vendor_map_deduped.csv"
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be created without creating it")
    parser.add_argument("--csv",    default=str(DEFAULT_CSV),
                        help=f"Deduped CSV path (default: {DEFAULT_CSV})")
    parser.add_argument("--report", action="store_true",
                        help="Print current Inbox status and exit")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    args = parser.parse_args()

    with open(args.config) as f:
        config = json.load(f)

    inbox_root = Path(config["paths"]["inbox_folder"])
    csv_path   = Path(args.csv)

    rows = read_deduped_csv(csv_path)
    logger.info("Loaded %d vendor entries from %s", len(rows), csv_path)

    if args.report:
        print_report(rows, inbox_root)
        return

    # Ensure root Inbox folder exists
    if not inbox_root.exists():
        if args.dry_run:
            print(f"[DRY RUN] Would create Inbox root: {inbox_root}")
        else:
            inbox_root.mkdir(parents=True, exist_ok=True)
            logger.info("Created Inbox root: %s", inbox_root)

    print(f"\nSetting up Inbox folders under: {inbox_root}")
    print(f"{'─'*60}")

    created, existed, skipped = setup_inbox_folders(rows, inbox_root, dry_run=args.dry_run)

    print(f"\n{'='*60}")
    if args.dry_run:
        print(f"[DRY RUN] Would create {created} folder(s)")
    else:
        print("✅ Done.")
        print(f"   Created:          {created}")
        print(f"   Already existed:  {existed}")
        print(f"   Skipped:          {skipped}")
    print()

    if not args.dry_run and created > 0:
        print("Run `--report` to see full Inbox status:")
        print("  python scripts/setup_inbox_folders.py --report")
    print()

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
