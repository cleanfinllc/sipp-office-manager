"""
step4_file.py — Step 4 of the AP Checker pipeline (filing/closeout).

For each invoice with status='approved' (set via AP Console in the dashboard):
  1. Locates the PDF — uses stored path, or searches all Inbox subfolders if
     the file has been moved since step 1.
  2. Resolves the destination folder using a 6-level cascade (see
     resolve_destination_folder docstring for the exact order).
  3. Moves the PDF to the resolved destination.
  4. Updates invoices table: status='filed' (or 'unrouted'), filed_path, filed_at.

Statuses set by this step:
  filed    — PDF moved to a permanent vendor folder
  unrouted — PDF moved to Inbox\\_Unrouted\\; add VENDOR_MAP entry and re-run --closeout-only
  error    — unexpected exception; check logs

Note: This is also the SINGLE source of routing truth as of Tier 2 refactor —
step 2 no longer routes; all Gemini folder routing happens here.

Usage:
    python scripts/step4_file.py [--invoice-id N] [--dry-run]
"""

import argparse
import glob as glob_module
import json
import structlog
import os
import shutil
import sys
from datetime import datetime, timezone

from _common import (
    ap_config_path, vendor_map_path as _vendor_map_path,
    safe_filename, extract_pdf_text as _extract_text,
    get_or_default_store, cleanup_tempfile, load_matching_config,
    validate_vendor_name, normalize_vendor_key,
)
from db_init import init_db, open_db, save_db
from folder_registry import load_registry, lookup, record, registrable

from core.gemini_helper import call_gemini_json
from core.prompts import render

logger = structlog.get_logger(__name__)

# ── PDF location ──────────────────────────────────────────────────────────────

def find_inbox_pdf(stored_path: str, inbox_root: str) -> str | None:
    """
    Return the actual path to the PDF.

    1. Try the stored path directly.
    2. If missing, search all Inbox subfolders by filename (handles cases where
       the file was moved manually or the vendor-guess folder changed).
    3. Return None if not found anywhere under inbox_root.
    """
    if stored_path and os.path.exists(stored_path):
        return stored_path

    filename = os.path.basename(stored_path) if stored_path else None
    if not filename:
        return None

    logger.info(
        "Stored path not found (%s) — searching Inbox for '%s'…",
        stored_path, filename
    )
    for found in glob_module.iglob(
        os.path.join(inbox_root, "**", filename), recursive=True
    ):
        logger.info("Found PDF at alternate location: %s", found)
        return found

    logger.warning("PDF '%s' not found anywhere under %s", filename, inbox_root)
    return None

# ── Folder inventory ──────────────────────────────────────────────────────────

def list_invoices_folders(invoices_root: str, store=None) -> list[str]:
    """
    Return sorted list of all immediate subdirectories of the invoices root
    that are NOT Inbox — these are the valid permanent filing destinations.
    """
    try:
        if store is not None:
            return sorted(f["name"] for f in store.list_folders(invoices_root) if f["name"].lower() != "inbox")
        return sorted(
            e.name for e in os.scandir(invoices_root)
            if e.is_dir() and e.name.lower() != "inbox"
        )
    except Exception as exc:
        logger.warning("Could not list folders under %s: %s", invoices_root, exc)
        return []

# ── Gemini routing ────────────────────────────────────────────────────────────

def _extract_pdf_text(pdf_path: str, max_chars: int = 4000) -> str:
    """Extract text from the first 3 pages of a PDF for routing context."""
    return _extract_text(pdf_path, max_pages=3, max_chars=max_chars)

def resolve_folder_with_llm(
    pdf_path: str,
    vendor_name: str,
    available_folders: list[str],
    config: dict,
    store=None,
) -> tuple[str | None, float, str]:
    """
    Ask Gemini to pick the correct filing folder from the actual invoices directory.
    Returns (folder_name_or_None, confidence_0_to_1, reason_string).
    """
    if not available_folders:
        return None, 0.0, "no available folders to choose from"

    pdf_text = ""
    if pdf_path:
        try:
            tmp_path = store.download_to_temp(pdf_path)
            pdf_text = _extract_pdf_text(str(tmp_path))
            cleanup_tempfile(tmp_path)
        except Exception:
            if os.path.exists(pdf_path):
                pdf_text = _extract_pdf_text(pdf_path)

    folder_list = "\n".join(f"  - {f}" for f in available_folders[:80])
    system = render("ap_folder_route_system")
    user = render("ap_folder_route", vendor_name=vendor_name, pdf_text=pdf_text,
                  folder_list=folder_list)

    data = call_gemini_json(system, user, retries=2)
    if not data:
        return None, 0.0, "Gemini call failed or API key not set"

    folder     = data.get("folder")
    confidence = float(data.get("confidence", 0.0))
    reason     = data.get("reason", "")

    if folder and folder in available_folders:
        logger.info("[Gemini] '%s' → '%s' (confidence=%.2f) — %s", vendor_name, folder, confidence, reason)
        return folder, confidence, reason

    if folder:
        match = next((f for f in available_folders if f.lower() == folder.lower()), None)
        if match:
            logger.info("[Gemini] case-corrected '%s' → '%s'", folder, match)
            return match, confidence * 0.9, reason
        folder_lower = folder.lower()
        match = next(
            (f for f in available_folders if folder_lower in f.lower() or f.lower() in folder_lower), None
        )
        if match:
            logger.info("[Gemini] partial match '%s' → '%s'", folder, match)
            return match, confidence * 0.75, reason

    return None, 0.0, f"Gemini returned folder '{folder}' not in available list"

# ── Folder resolution cascade ─────────────────────────────────────────────────
# safe_filename is imported from _common above; _UNKNOWN_PREFIXES guards the
# auto-create level of the routing cascade.

_safe_filename = safe_filename  # local alias for backwards compat within this file

_UNKNOWN_PREFIXES = ("unknown", "unknown_")

def _is_clean_vendor_name(name: str) -> bool:
    """
    True if name is safe to use as a new invoices folder.
    Rejects blank, very short, and 'Unknown*' placeholder names.
    """
    if not name or len(name.strip()) < 4:
        return False
    return not any(name.lower().strip().startswith(p) for p in _UNKNOWN_PREFIXES)

def resolve_destination_folder(
    row,
    vendor_map: dict,
    invoices_root: str,
    config: dict,
    pdf_path: str = None,
    store=None,
    registry: dict | None = None,
) -> tuple[str, str]:
    """
    Determine the filing destination for an approved invoice.
    Returns (folder_name, resolution_method_string).

    Seven-level cascade (stops at first successful match):

      1. DB vendor_folder with vendor_match_score >= filing_confidence_threshold
         → high confidence from step 2; trust it
      1r. vendor_folder_registry (folder_registry.py) — the vendor's folder,
         proposed by its first filing or confirmed by a person; no LLM call,
         so one vendor's bills cannot scatter across folders
      2. VENDOR_MAP exact lowercase match on vendor_name
         → manually curated; always trust
      3. Gemini — reads PDF text + lists actual invoices folders, asks LLM
         → accepted only if Gemini confidence >= llm_min_confidence
      4. DB vendor_folder with any match score (low-confidence fallback)
         → better than creating a wrong folder; logged as warning
      5. Known folder: vendor_name matches (normalised) an existing invoices
         folder or a VENDOR_MAP value. A NEW name is never auto-created into a
         folder; it falls through to _Unrouted for a human to map.
      6. _Unrouted — <invoices_root>/Inbox/_Unrouted/ — only for garbage names
         → status='unrouted'; admin adds VENDOR_MAP entry and re-runs --closeout-only
    """
    matching_cfg = load_matching_config(config)
    threshold    = matching_cfg["filing_confidence_threshold"]
    min_llm      = matching_cfg["llm_min_confidence"]

    vendor        = (row["vendor_name"] or "").strip()
    vendor_folder = row["vendor_folder"]
    score         = row["vendor_match_score"] or 0

    # ── Level 0: super-high-confidence — skip LLM and folder-list entirely ─────
    # vendor_match_score >= 0.85 means the AI intake identified this vendor with
    # very high certainty AND we already have a filing folder recorded in the DB.
    # Trust it unconditionally; no Gemini call needed.
    if vendor_folder and score >= 0.85:
        logger.info(
            "[routing] Level 0 — super-high-confidence (score=%s): '%s'",
            score, vendor_folder,
        )
        return vendor_folder, f"DB routing level-0 (score={score})"

    # ── Level 1: high-confidence DB match ─────────────────────────────────────
    if vendor_folder and score >= threshold:
        logger.info(
            "[routing] Level 1 — DB high-confidence (score=%s): '%s'",
            score, vendor_folder
        )
        return vendor_folder, f"DB routing (score={score})"

    # ── Level 1r: the vendor's registered folder ──────────────────────────────
    entry = lookup(registry or {}, vendor)
    if entry and entry.get("folder"):
        logger.info("[routing] Level 1r — registry (%s): '%s' → '%s'",
                    entry.get("status"), vendor, entry["folder"])
        return entry["folder"], f"registry ({entry.get('status')})"

    # ── Level 2: VENDOR_MAP exact ──────────────────────────────────────────────
    vendor_lower = vendor.lower()
    if vendor_lower and vendor_lower in vendor_map:
        mapped = vendor_map[vendor_lower]
        if mapped:
            logger.info("[routing] Level 2 — VENDOR_MAP exact: '%s' → '%s'", vendor, mapped)
            return mapped, "VENDOR_MAP exact"

    # ── Level 3: Gemini ───────────────────────────────────────────────────────
    available = list_invoices_folders(invoices_root, store=store)
    if available:
        logger.info(
            "[routing] Level 3 — Gemini (score=%s) for vendor '%s'", score, vendor
        )
        folder, confidence, reason = resolve_folder_with_llm(
            pdf_path or "", vendor, available, config, store=store
        )
        if folder and confidence >= min_llm:
            return folder, f"Gemini (confidence={confidence:.2f})"
        logger.info(
            "[routing] Gemini below threshold (confidence=%.2f < %.2f): %s",
            confidence, min_llm, reason
        )
    else:
        logger.warning("[routing] Level 3 skipped — no folders found under %s", invoices_root)

    # ── Level 4: low-confidence DB folder ─────────────────────────────────────
    if vendor_folder:
        logger.warning(
            "[routing] Level 4 — low-confidence DB folder (score=%s): '%s'",
            score, vendor_folder
        )
        return vendor_folder, f"DB routing low-confidence (score={score})"

    # ── Level 5: a folder this vendor name already maps to ───────────────────
    # This level used to AUTO-CREATE a folder from whatever vendor_name the row
    # carried. step 2 let Gemini's first-line-of-the-page vendor through
    # unvalidated, so a street address became a folder (production row 347 was
    # filed under a person's name). A name now routes only when it is KNOWN: a
    # VENDOR_MAP value, or an existing invoices folder it matches after
    # normalisation. An unknown name goes to _Unrouted for a human to map.
    if _is_clean_vendor_name(vendor) and validate_vendor_name(vendor):
        key = normalize_vendor_key(vendor)
        known = {normalize_vendor_key(f): f for f in (available or [])}
        known.update({normalize_vendor_key(v): v for v in vendor_map.values() if v})
        if key and key in known:
            logger.warning(
                "[routing] Level 5 — known folder by normalised name: '%s' → '%s'",
                vendor, known[key])
            return known[key], f"known folder ({known[key]})"

    # ── Level 6: _Unrouted — only for genuinely unresolvable names ─────────────
    logger.warning(
        "[routing] Level 6 — vendor name '%s' cannot be used as a folder → _Unrouted. "
        "Add an entry to vendor-map.json and re-run --closeout-only.",
        vendor
    )
    return "_Unrouted", "unrouted — add to vendor-map.json and re-run"

# ── File move ─────────────────────────────────────────────────────────────────

def move_pdf(pdf_path: str, invoices_root: str, folder_name: str, dry_run: bool, store=None) -> str:
    """
    Move PDF to <invoices_root>/<folder_name>/.
    _Unrouted files go to <invoices_root>/Inbox/_Unrouted/ (clearly not a permanent folder).
    Returns the new path (provider-relative when store is provided, absolute otherwise).
    """
    if store is not None:
        # Storage-provider path: pdf_path is provider-relative
        if folder_name == "_Unrouted":
            dst_folder = f"{invoices_root}/Inbox/_Unrouted"
        else:
            dst_folder = f"{invoices_root}/{_safe_filename(folder_name)}"

        if dry_run:
            logger.info("[DRY RUN] Would move: %s → %s", pdf_path, dst_folder)
            return f"{dst_folder}/{pdf_path.split('/')[-1]}"

        store.makedirs(dst_folder)
        new_path = store.move(pdf_path, dst_folder)
        logger.info("Moved PDF:\n  FROM: %s\n  TO:   %s", pdf_path, new_path)
        return new_path

    # Legacy local filesystem path
    if folder_name == "_Unrouted":
        dest_dir = os.path.join(invoices_root, "Inbox", "_Unrouted")
    else:
        dest_dir = os.path.join(invoices_root, _safe_filename(folder_name))

    filename  = os.path.basename(pdf_path)
    dest_path = os.path.join(dest_dir, filename)

    if dry_run:
        logger.info("[DRY RUN] Would move:\n  FROM: %s\n  TO:   %s", pdf_path, dest_path)
        return dest_path

    os.makedirs(dest_dir, exist_ok=True)

    # Avoid overwrite — append _2, _3, …
    base, ext = os.path.splitext(dest_path)
    counter = 2
    while os.path.exists(dest_path):
        dest_path = f"{base}_{counter}{ext}"
        counter += 1

    shutil.move(pdf_path, dest_path)
    logger.info("Moved PDF:\n  FROM: %s\n  TO:   %s", pdf_path, dest_path)

    # Remove empty Inbox vendor subfolder (keeps Inbox tidy)
    try:
        source_dir = os.path.dirname(pdf_path)
        inbox_norm = os.path.normpath(invoices_root + os.sep + "inbox")
        source_norm = os.path.normpath(source_dir)
        if (
            os.path.isdir(source_dir)
            and not os.listdir(source_dir)
            and "inbox" in source_dir.lower()
            and source_norm.lower() != inbox_norm.lower()
        ):
            os.rmdir(source_dir)
            logger.info("Removed empty Inbox subfolder: %s", source_dir)
    except Exception:
        pass

    return dest_path

# ── Main ──────────────────────────────────────────────────────────────────────

def _settled_without_inbox_copy(row, stored_path: str, invoices_root: str, vendor_map, config, store):
    """(filed_path, folder_name) when a `paid` row's PDF already sits in a vendor
    folder although its inbox copy is gone; None otherwise."""
    if store is None or row["status"] != "paid" or not stored_path:
        return None
    filename = stored_path.split("/")[-1]
    try:
        folder_name, _method = resolve_destination_folder(
            row, vendor_map, invoices_root, config, pdf_path=None, store=store)
    except Exception:
        return None
    if not folder_name or folder_name == "_Unrouted":
        return None
    candidate = f"{invoices_root}/{_safe_filename(folder_name)}/{filename}"
    try:
        return (candidate, folder_name) if store.exists(candidate) else None
    except Exception:
        return None


def _already_filed_copy(row, pdf_path: str, invoices_root: str, folder_name: str, store) -> str | None:
    """Path of a same-named PDF already in the destination, for a `paid` row only."""
    if store is None or row["status"] != "paid" or folder_name == "_Unrouted":
        return None
    candidate = f"{invoices_root}/{_safe_filename(folder_name)}/{pdf_path.split('/')[-1]}"
    try:
        return candidate if store.exists(candidate) else None
    except Exception:
        return None


def _load_registry(conn) -> tuple[dict, bool]:
    """(registry, usable). A database without the table (migration 0006 not
    yet applied) files exactly as before; the savepoint keeps the failed
    SELECT from aborting the step's transaction."""
    try:
        conn.execute("SAVEPOINT step4_registry")
        registry = load_registry(conn)
        conn.execute("RELEASE SAVEPOINT step4_registry")
        return registry, True
    except Exception as exc:
        try:
            conn.execute("ROLLBACK TO SAVEPOINT step4_registry")
        except Exception:
            pass
        logger.warning("Vendor folder registry unavailable (%s) — filing without it", exc)
        return {}, False


def _status_after_filing(current: str, folder_name: str) -> str:
    """A filed approval becomes `filed` (or `unrouted`); a `paid` row stays
    `paid` — filing is bookkeeping for it, not a lifecycle step."""
    if current == "paid":
        return "paid"
    return "filed" if folder_name != "_Unrouted" else "unrouted"


def check_closeout(config: dict, invoice_id: int = None, dry_run: bool = False, store=None) -> int:
    """Run step 4. Returns number of invoices processed (filed + unrouted)."""

    store = get_or_default_store(store)
    init_db(config)
    conn, dest_db, tmp_db = open_db(config)

    invoices_root = config["paths"]["invoices_root"]
    inbox_root   = config["paths"]["inbox_folder"]

    # Load vendor map for level-2 routing
    vendor_map_file = _vendor_map_path()
    with open(vendor_map_file) as f:
        vendor_map = json.load(f).get("vendor_map", {})

    # Fetch invoices approved via AP Console, plus historical `paid` rows whose
    # PDF is still in the inbox — settled bills are filed for the record too.
    if invoice_id:
        rows = conn.execute(
            "SELECT * FROM invoices WHERE id = ? AND (status = 'approved' "
            "OR (status = 'paid' AND filed_path IS NULL))",
            (invoice_id,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM invoices WHERE status = 'approved' "
            "OR (status = 'paid' AND filed_path IS NULL)"
        ).fetchall()

    logger.info("Filing %d approved/paid invoice(s)", len(rows))
    processed_count = 0
    registry, registry_ok = _load_registry(conn)

    for row in rows:
        inv_id = row["id"]

        logger.info(
            "Filing approved invoice %d (%s $%.2f)",
            inv_id,
            row["vendor_name"] or "(unknown vendor)",
            row["amount_due"] or 0.0,
        )

        try:
            # ── 1. Locate the PDF ─────────────────────────────────────────────
            stored_path = row["inbox_path"]
            if store.exists(stored_path):
                pdf_path = stored_path
            else:
                # Fall back to local os.path search for legacy absolute paths
                pdf_path = find_inbox_pdf(stored_path, inbox_root)
            if not pdf_path:
                # A paid (historical) row whose inbox copy is already gone
                # but whose PDF sits in its vendor folder is FILED, not lost:
                # the 2026-11-09 recovery moved 28 PDFs and was then killed
                # by the job timeout before the step's single commit, so the
                # next run found no inbox copy and would have flagged every
                # one of them as an error.
                settled = _settled_without_inbox_copy(row, stored_path, invoices_root, vendor_map, config, store)
                if settled:
                    conn.execute(
                        "UPDATE invoices SET filed_path = ?, filed_at = ?, "
                        "vendor_folder = COALESCE(vendor_folder, ?) WHERE id = ?",
                        (settled[0], datetime.now(timezone.utc).isoformat(), settled[1], inv_id))
                    conn.commit()
                    logger.info("Invoice %d already in its vendor folder: %s", inv_id, settled[0])
                    processed_count += 1
                    continue
                raise FileNotFoundError(
                    f"PDF not found at stored path '{stored_path}' "
                    f"and not found anywhere under {inbox_root}."
                )

            # ── 2. Resolve destination ────────────────────────────────────────
            folder_name, method = resolve_destination_folder(
                row, vendor_map, invoices_root, config, pdf_path=pdf_path, store=store,
                registry=registry,
            )

            # ── 3. Move the file ──────────────────────────────────────────────
            # A historical (paid) invoice was usually filed by hand months ago:
            # the vendor folder already holds its PDF. Moving the re-fetched
            # inbox copy beside it duplicates the file (Drive allows two files
            # of one name) — and the O&M PDF scan then counts the bill twice.
            existing = _already_filed_copy(row, pdf_path, invoices_root, folder_name, store)
            if existing:
                if not dry_run:
                    store.delete(pdf_path)
                logger.info("Already filed: %s — inbox copy removed, keeping %s",
                            pdf_path.split("/")[-1], existing)
                filed_path = existing
            else:
                filed_path = move_pdf(pdf_path, invoices_root, folder_name, dry_run, store=store)

            if not dry_run:
                # ── 4. Update DB ──────────────────────────────────────────────
                new_status = _status_after_filing(row["status"], folder_name)
                conn.execute(
                    """
                    UPDATE invoices SET
                        filed_path    = ?,
                        vendor_folder = COALESCE(vendor_folder, ?),
                        status        = ?,
                        filed_at      = ?
                    WHERE id = ?
                    """,
                    (
                        filed_path,
                        folder_name if folder_name != "_Unrouted" else None,
                        new_status,
                        datetime.now(timezone.utc).isoformat(),
                        inv_id,
                    ),
                )
                # A vendor's first filing proposes its folder; the next bill
                # (this run or a later one) follows it instead of asking
                # Gemini again. A person confirms or changes it through the
                # weekly audit (step5_audit.py).
                if registry_ok and not method.startswith("registry") \
                        and registrable(row["vendor_name"], folder_name) \
                        and not lookup(registry, row["vendor_name"]):
                    if record(conn, row["vendor_name"], folder_name, source="filing"):
                        registry[normalize_vendor_key(row["vendor_name"])] = {
                            "folder": folder_name, "status": "proposed",
                            "vendor_name": row["vendor_name"]}

                # Commit per row. The step used to commit once at the end
                # (save_db); a run killed mid-step — the 30-minute job timeout
                # on 2026-11-09 — had already moved the PDFs in Drive and lost
                # every row's filed_path, leaving the table claiming "unfiled"
                # for files that were no longer in the inbox.
                conn.commit()
                if new_status == "unrouted":
                    logger.warning(
                        "⚠  Invoice %d moved to _Unrouted (vendor: '%s'). "
                        "Add an entry to vendor-map.json then re-run: "
                        "python scripts\\run_ap_checker.py --closeout-only",
                        inv_id, row["vendor_name"]
                    )
                elif "auto-created" in method:
                    logger.warning(
                        "⚠  Invoice %d: NEW vendor folder auto-created → '%s'. "
                        "Add to vendor-map.json to make this permanent.",
                        inv_id, folder_name
                    )
                else:
                    logger.info(
                        "Invoice %d filed → '%s' via %s", inv_id, folder_name, method
                    )

            processed_count += 1

        except Exception as exc:
            logger.error("Error filing invoice %d: %s", inv_id, exc, exc_info=True)
            if not dry_run:
                # A paid row stays paid: filing is bookkeeping for it, and
                # 'error' would pull a settled bill back into the work queue.
                if row["status"] == "paid":
                    conn.execute(
                        "UPDATE invoices SET error_message=? WHERE id=?",
                        (f"Filing failed: {exc}", inv_id),
                    )
                else:
                    conn.execute(
                        "UPDATE invoices SET status='error', error_message=? WHERE id=?",
                        (f"Filing failed: {exc}", inv_id),
                    )
                conn.commit()

    if not dry_run:
        save_db(conn, dest_db, tmp_db)
    else:
        conn.close()

    logger.info("Step 4 complete: %d invoice(s) processed", processed_count)
    return processed_count

# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Step 4 — File approved invoices to permanent vendor folders"
    )
    parser.add_argument("--invoice-id", type=int, help="File a specific invoice by DB id")
    parser.add_argument("--dry-run", action="store_true", help="Preview moves without executing")
    parser.add_argument("--config", default=ap_config_path())
    args = parser.parse_args()

    with open(args.config) as f:
        config = json.load(f)

    n = check_closeout(config, invoice_id=args.invoice_id, dry_run=args.dry_run)
    sys.exit(0 if n >= 0 else 1)

from core.logging_config import configure_logging
configure_logging()

if __name__ == "__main__":
    main()
