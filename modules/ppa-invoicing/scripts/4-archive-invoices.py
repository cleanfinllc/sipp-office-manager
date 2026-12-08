#!/usr/bin/env python3
"""
4_archive_invoices.py
---------------------
Step 4: Copy downloaded invoice PDFs to the LLC archive folders.

For each invoice PDF in downloads/invoices/YYYY-MM/:
  - Reads the LLC→file mapping written by Script 3 (YYYY-MM_invoice_downloads.json)
  - Reads LLC base paths from llc-archive-paths.json
  - Creates the month folder if it does not exist:
      {base_path}\\{Month YYYY}\\          e.g.  ...\\March 2026\\
  - Copies the PDF with a billing-period date prefix:
      YYYY-MM-DD-YYYY-MM-DD_{original_filename}.pdf

Usage:
    python 4_archive_invoices.py                  # targets previous calendar month
    python 4_archive_invoices.py --month 2026-03  # specific month
    python 4_archive_invoices.py --dry-run        # preview without copying

Prerequisites:
    - Script 3 must have run first (writes YYYY-MM_invoice_downloads.json)
    - Archive base paths (from llc-archive-paths.json) must be accessible
    - llc-archive-paths.json must have a base_path for each LLC
"""

import argparse
import json
import re
import structlog
import sys
from calendar import monthrange
from datetime import date, datetime
from pathlib import Path

# ─── Paths ────────────────────────────────────────────────────────────────────
SCRIPTS_DIR        = Path(__file__).parent.resolve()
PROJECT_DIR        = SCRIPTS_DIR.parent
sys.path.insert(0, str(PROJECT_DIR.parent.parent))
from core.config_loader import module_config_path
ARCHIVE_CONFIG = module_config_path("ppa-invoicing", "llc-archive-paths.json")

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from db.connection import get_connection as _get_db_conn

import os as _os

_ON_CLOUD = bool(_os.environ.get("K_SERVICE") or _os.environ.get("K_JOB") or _os.environ.get("CLOUD_RUN")
                 or _os.environ.get("CLOUD_PLATFORM"))
_GCS_BUCKET = _os.environ.get("GCS_BUCKET", "")

# ─── Storage backend (from config/storage.json) ───────────────────────────────
# The archive step files invoices where config/storage.json says — Google
# Drive for this tenant. It used to divert to GCS whenever GCS_BUCKET was set,
# and every Cloud Run job sets it (it is the config/data bucket), so from the
# 2026-08-14 cloud cutover no invoice reached the Drive billing folders:
# August and September 2026 existed only in the bucket. GCS is used only when
# storage.json selects it.

_STORAGE_CFG: dict | None = None
_STORAGE_BACKEND: str = "auto"  # "gdrive" | "local" | "s3" | "auto"

def _load_storage_config() -> tuple[dict, str]:
    """Load storage.json (local-first). Returns (config_dict, backend_name)."""
    global _STORAGE_CFG, _STORAGE_BACKEND
    if _STORAGE_CFG is not None:
        return _STORAGE_CFG, _STORAGE_BACKEND
    try:
        from core.config_loader import get_config
        _STORAGE_CFG = get_config("storage")
    except Exception as e:
        log.warning(f"Could not read storage.json ({e}); defaulting to auto")
        _STORAGE_CFG = {}
    _STORAGE_BACKEND = _STORAGE_CFG.get("backend", "auto")
    return _STORAGE_CFG, _STORAGE_BACKEND

def _drive_relative_path(dest_dir_str: str) -> str:
    """Normalize a configured archive path to a Drive-relative path.
    Accepts already-relative paths and legacy absolute/mounted forms.
    e.g. "Project Construction and Operations/Entity2 LLC/PPA Billing/June 2026"
    """
    rel = dest_dir_str.replace("\\", "/")
    for prefix in ("J:/", "J:\\", "/mnt/j/", "/mnt/j"):
        pfx = prefix.replace("\\", "/")
        if rel.startswith(pfx):
            rel = rel[len(pfx):]
            break
    return rel.lstrip("/")

# ─── Logging ──────────────────────────────────────────────────────────────────
log = structlog.get_logger(__name__)

# ─── Helpers ──────────────────────────────────────────────────────────────────

def month_folder_name(target: date, fmt: str) -> str:
    """Return the month sub-folder name from the configured format string.

    Supported format tokens:
      'MMMM YYYY'  →  March 2026   (full month name + 4-digit year)
      'MMM-YY'     →  Mar-26       (abbreviated month + 2-digit year)
    Any other strftime-compatible string is passed through directly.
    """
    # Map our human-readable tokens to strftime codes
    fmt_map = {
        "MMMM YYYY": "%B %Y",
        "MMM-YY":    "%b-%y",
    }
    return target.strftime(fmt_map.get(fmt, fmt))

def date_range_prefix(target: date) -> str:
    """Return the YYYY-MM-DD-YYYY-MM-DD_ filename prefix.
    e.g. date(2026, 3, 1) → '2026-03-01-2026-03-31_'
    """
    last_day = monthrange(target.year, target.month)[1]
    start    = target.replace(day=1)
    end      = target.replace(day=last_day)
    return f"{start.strftime('%Y-%m-%d')}-{end.strftime('%Y-%m-%d')}_"

def load_archive_config() -> tuple[dict, str]:
    """Load llc-archive-paths.json.
    Returns (llcs dict, month_folder_format string).
    """
    if not ARCHIVE_CONFIG.exists():
        log.error(f"Archive config not found: {ARCHIVE_CONFIG}")
        log.error("Create llc-archive-paths.json with base_path for each LLC.")
        sys.exit(1)

    try:
        cfg = json.loads(ARCHIVE_CONFIG.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        log.error(f"llc-archive-paths.json is not valid JSON: {e}")
        sys.exit(1)

    llcs = cfg.get("llcs", {})
    if not llcs:
        log.error("'llcs' section missing or empty in llc-archive-paths.json")
        sys.exit(1)

    folder_fmt = cfg.get("month_folder_format", "MMMM YYYY")
    return llcs, folder_fmt

def load_download_map(month_str: str) -> dict:
    """Load the LLC→[file paths] map written by Script 3.
    Returns {project_co: [Path, ...]}
    """
    map_file = PROJECT_DIR / "downloads" / f"{month_str}_invoice_downloads.json"
    if not map_file.exists():
        log.error(
            f"Download map not found: {map_file}\n"
            f"Run Script 3 first for {month_str} to generate this file."
        )
        sys.exit(1)

    try:
        raw = json.loads(map_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        log.error(f"Download map JSON is corrupt: {e}")
        sys.exit(1)

    return {llc: [Path(p) for p in paths] for llc, paths in raw.items()}

def upsert_invoice_archive(month_str: str, project_co: str,
                           source_path: Path, dest_path: Path) -> None:
    try:
        conn = _get_db_conn("office_manager")
        conn.execute(
            """INSERT INTO invoice_archives (month, project_co, source_path, dest_path)
               VALUES (?, ?, ?, ?)
               ON CONFLICT (month, project_co) DO UPDATE SET
                 source_path = EXCLUDED.source_path,
                 dest_path   = EXCLUDED.dest_path,
                 archived_at = NOW()""",
            (month_str, project_co, str(source_path), str(dest_path)),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.debug("DB archive record skipped: %s", e)

def _archive_file(src_path: Path, dest_dir_str: str, filename: str) -> bool:
    """Copy src_path to dest_dir/filename. Returns True on success.

    Storage routing (honors config/storage.json):
      - Cloud Run + GCS_BUCKET → GCS
      - otherwise              → Google Drive API
    """
    _, _backend_cfg = _load_storage_config()
    # ── GCS only when storage.json selects it ────────────────────────────────
    if _backend_cfg == "gcs" and _GCS_BUCKET:
        try:
            from google.cloud import storage as gcs
            client = gcs.Client()
            bucket = client.bucket(_GCS_BUCKET)
            blob_name = f"invoices/archive/{dest_dir_str.lstrip('/')}/{filename}"
            blob = bucket.blob(blob_name)
            blob.upload_from_filename(str(src_path))
            log.info(f"    Archived to GCS: gs://{_GCS_BUCKET}/{blob_name}")
            return True
        except Exception as e:
            log.warning(f"    GCS archive failed: {e}")
            return False

    # ── Determine backend from config/storage.json ───────────────────────────
    _, backend = _load_storage_config()

    # ── gdrive backend: go DIRECTLY to Google Drive API ─────────────────────
    # config/storage.json explicitly says backend="gdrive".
    if backend == "gdrive":
        try:
            import sys as _sys
            if str(_REPO_ROOT) not in _sys.path:
                _sys.path.insert(0, str(_REPO_ROOT))
            from core.providers.storage.factory import get_storage_provider
            store = get_storage_provider(_STORAGE_CFG)
            rel_path = _drive_relative_path(dest_dir_str)
            dest_drive_path = f"{rel_path}/{filename}"
            with open(str(src_path), "rb") as _fh:
                data = _fh.read()
            store.write_bytes(dest_drive_path, data)  # auto-makedirs
            log.info(f"    Archived to Drive → {dest_drive_path}")
            return True
        except Exception as e:
            log.warning(f"    Drive archive failed: {e}")
            return False

    # ── Any other backend → Google Drive API ────────────────────────────────
    # (local/J: filesystem storage was removed — everything files to Drive.)
    try:
        import sys as _sys
        if str(_REPO_ROOT) not in _sys.path:
            _sys.path.insert(0, str(_REPO_ROOT))
        from core.providers.storage.factory import get_storage_provider
        store = get_storage_provider(_STORAGE_CFG or {})
        rel_path = _drive_relative_path(dest_dir_str)
        dest_drive_path = f"{rel_path}/{filename}"
        with open(str(src_path), "rb") as _fh:
            data = _fh.read()
        store.write_bytes(dest_drive_path, data)  # auto-makedirs
        log.info(f"    Archived to Drive → {dest_drive_path}")
        return True
    except Exception as e:
        log.warning(f"    Drive archive failed: {e}")
        log.error(f"FAIL {src_path.parent.parent.name}: could not archive to Google Drive")
        return False

# ─── Canonical names and stale copies ─────────────────────────────────────────

_PERIOD_PREFIX_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}-\d{4}-\d{2}-\d{2}_)+")


_ONE_PERIOD_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-\d{2}-\d{4}-\d{2}-\d{2}_")


def source_period_mismatch(src_name: str, target_month: date) -> str | None:
    """Reason when the source file's own period prefix is another month.

    ``canonical_name`` strips whatever prefix the file carries and applies the
    target month's, which is right for a double-prefixed name but also
    relabelled an August PDF as September -- AR then ingested a second copy of
    the earlier month. Step 3 no longer maps a wrong-period LLC; this re-checks
    so a stale or hand-edited map cannot reintroduce it.
    """
    name = Path(src_name).name
    want = (target_month.year, target_month.month)
    while True:
        m = _ONE_PERIOD_PREFIX_RE.match(name)
        if not m:
            return None
        if (int(m.group(1)), int(m.group(2))) != want:
            return (f"source file is for {m.group(1)}-{m.group(2)}, not "
                    f"{target_month.strftime('%Y-%m')} -- not archived ({Path(src_name).name})")
        name = name[m.end():]


def canonical_name(src_name: str, prefix: str) -> str:
    """The one archive filename for this invoice and month.

    Source files already carry a period prefix. Prepending another one blindly
    produced '2026-09-01-2026-09-30_2026-08-01-2026-08-31_NVSD PPA Invoice.pdf'
    — a name that disguised an August PDF as a September one. Strip every
    leading period prefix, then apply the target month's.
    """
    return prefix + _PERIOD_PREFIX_RE.sub("", src_name)


def stale_copies(existing: list[str], dest_name: str) -> list[str]:
    """Other files in the month folder that are this same invoice under a
    different (wrong) period prefix — replaced, not kept alongside."""
    base = _PERIOD_PREFIX_RE.sub("", dest_name)
    return [n for n in existing
            if n != dest_name and _PERIOD_PREFIX_RE.match(n)
            and _PERIOD_PREFIX_RE.sub("", n) == base]


def _remove_stale_copies(dest_dir_str: str, dest_name: str) -> list[str]:
    """Delete wrong-period copies of this invoice from the Drive month folder."""
    _, backend = _load_storage_config()
    if backend == "gcs":
        return []
    try:
        from core.providers.storage.factory import get_storage_provider
        store = get_storage_provider(_STORAGE_CFG or {})
        rel = _drive_relative_path(dest_dir_str)
        try:
            names = [f.get("name") if isinstance(f, dict) else str(f)
                     for f in store.list_files(rel)]
        except FileNotFoundError:
            return []
        removed = []
        for n in stale_copies(names, dest_name):
            store.delete(f"{rel}/{n}")
            removed.append(n)
            log.info(f"    Removed stale copy → {rel}/{n}")
        return removed
    except Exception as e:
        log.warning(f"    Stale-copy cleanup skipped: {e}")
        return []


# ─── Archive logic ────────────────────────────────────────────────────────────

def archive_invoices(target_month: date, dry_run: bool) -> dict:
    """Copy each LLC's invoice PDF to its configured archive folder.

    Returns:
      {
        "copied":          [(llc, src_path, dest_path), ...],
        "skipped":         [(llc, src_path, dest_path, reason), ...],
        "errors":          [(llc, src_path, error_msg), ...],
        "no_config":       [project_co, ...],   # missing from llc-archive-paths.json
        "drive_missing":   [project_co, ...],   # base_path not reachable
      }
    """
    llc_archive_cfg, folder_fmt = load_archive_config()
    month_str   = target_month.strftime("%Y-%m")
    folder_name = month_folder_name(target_month, folder_fmt)
    prefix      = date_range_prefix(target_month)
    dl_map      = load_download_map(month_str)

    results = {
        "copied":        [],
        "skipped":       [],
        "errors":        [],
        "no_config":     [],
        "drive_missing": [],
    }

    log.info(f"{'[DRY RUN] ' if dry_run else ''}Archive — {folder_name}")
    log.info(f"  Config       : {ARCHIVE_CONFIG.name}")
    log.info(f"  Folder format: {folder_fmt}  →  '{folder_name}'")
    log.info(f"  Date prefix  : {prefix.rstrip('_')}")
    log.info(f"  LLCs in map  : {len(dl_map)}")
    log.info("")

    for project_co, src_paths in dl_map.items():

        # ── Look up base path ────────────────────────────────────────────────
        llc_cfg = llc_archive_cfg.get(project_co, {})
        base    = llc_cfg.get("base_path", "").strip()

        if not base:
            log.warning(f"  ⚠  {project_co}: not found in llc-archive-paths.json — skipped")
            results["no_config"].append(project_co)
            continue

        # ── Compute destination ──────────────────────────────────────────────
        base_path = Path(base)
        dest_dir_str = str(base_path / folder_name)

        if _ON_CLOUD:
            # Cloud Run: no local path to verify; _archive_file handles GCS
            log.info(f"  {project_co}: archiving via GCS")
        elif not base_path.exists():
            # J: drive not mounted — will fall back to Google Drive in _archive_file
            log.info(f"  {project_co}: J: drive not mounted, will try Google Drive fallback")

            dest_dir = base_path / folder_name
            if dry_run:
                log.info(f"  [DRY RUN] {project_co}")
                log.info(f"    Dest folder : {dest_dir}")
                log.info(f"    Folder exists: {dest_dir.exists()}")

        # ── Copy each PDF ─────────────────────────────────────────────────────
        for src in src_paths:
            src = Path(src)

            if not src.exists():
                msg = f"Source file missing: {src}"
                log.warning(f"  ⚠  {project_co}: {msg}")
                results["errors"].append((project_co, src, msg))
                continue

            mismatch = source_period_mismatch(src.name, target_month)
            if mismatch:
                log.error(f"  FAIL  {project_co}: {mismatch}")
                results["errors"].append((project_co, src, mismatch))
                continue

            dest_name = canonical_name(src.name, prefix)
            dest_path = Path(dest_dir_str) / dest_name

            # Always (over)write: the target folder must hold THIS run's invoice.
            # Skipping on an existing DB record kept whatever an earlier, wrong
            # run had filed. Writing the same name again is an in-place update.

            if dry_run:
                log.info(f"    Would copy : {src.name}")
                log.info(f"           → {dest_dir_str}\\{dest_name}")
                results["copied"].append((project_co, src, dest_path))
                continue

            ok = _archive_file(src, dest_dir_str, dest_name)
            if ok:
                _remove_stale_copies(dest_dir_str, dest_name)
            if ok:
                log.info(f"  ✓  {project_co}: {dest_name}")
                results["copied"].append((project_co, src, dest_path))
                upsert_invoice_archive(month_str, project_co, src, dest_path)
            else:
                log.error(f"  FAIL  {project_co}: archive failed — {dest_name}")
                results["errors"].append((project_co, src, f"Archive failed: {dest_name}"))

    return results

# ─── Summary ──────────────────────────────────────────────────────────────────

def print_summary(results: dict, target_month: date,
                  folder_fmt: str, dry_run: bool) -> None:
    verb        = "Would copy" if dry_run else "Copied"
    folder_name = month_folder_name(target_month, folder_fmt)
    tag         = "[DRY RUN] " if dry_run else ""

    print(f"\n{'='*62}")
    print(f"  {tag}Archive complete — {folder_name}")
    print(f"  {verb:<12}: {len(results['copied'])}")
    print(f"  {'Skipped':<12}: {len(results['skipped'])}  (already existed)")
    print(f"  {'Errors':<12}: {len(results['errors'])}")

    if results["no_config"]:
        print("\n  ⚠  Not configured in llc-archive-paths.json:")
        for llc in results["no_config"]:
            print(f"       {llc}")
        print("     → Add a base_path entry to llc-archive-paths.json")

    if results["drive_missing"]:
        print("\n  FAIL  Archive base path not found (storage accessible?):")
        for llc in results["drive_missing"]:
            print(f"       {llc}")

    if results["errors"]:
        print("\n  FAIL  Errors:")
        for llc, src, msg in results["errors"]:
            print(f"       {llc}: {msg}")

    if results["copied"] and not dry_run:
        print("\n  Destinations:")
        for llc, src, dest in results["copied"]:
            print(f"       {llc}")
            print(f"         -> {dest}")

    print(f"{'='*62}")

# ─── Entry point ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Step 4: Archive invoice PDFs to LLC archive folders"
    )
    parser.add_argument(
        "--month", default=None,
        help="Target month as YYYY-MM (default: previous calendar month)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be copied without actually copying",
    )
    args = parser.parse_args()

    # ── Resolve target month ─────────────────────────────────────────────────
    if args.month:
        try:
            target_month = datetime.strptime(args.month, "%Y-%m").date()
        except ValueError:
            log.error(f"Invalid --month '{args.month}' — use YYYY-MM format.")
            sys.exit(1)
    else:
        today = date.today()
        target_month = (
            date(today.year - 1, 12, 1) if today.month == 1
            else date(today.year, today.month - 1, 1)
        )

    month_str = target_month.strftime("%Y-%m")

    log.info(f"{'='*62}")
    log.info(f"Step 4: Archive Invoices — {target_month.strftime('%B %Y')}")
    log.info(f"{'='*62}")

    # Run
    results    = archive_invoices(target_month, dry_run=args.dry_run)
    _, fmt     = load_archive_config()
    print_summary(results, target_month, fmt, dry_run=args.dry_run)

    if results["errors"]:
        sys.exit(1)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
