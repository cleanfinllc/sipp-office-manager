#!/usr/bin/env python3
"""ocr-statement-names.py — OCR unnamed statement PDFs with Gemini (OPEN_WORK item 6).

70 of 576 archive files are image-only scans (UNREADABLE) and 5 extract text
but declare no account/period (UNPARSEABLE). This script reads those with
Gemini's native PDF understanding (shared core.gemini_helper
.call_gemini_with_documents, same path as scripts/extract_covenants.py) and
PROPOSES names, reusing every derivation + guard-rail from
migrate-statement-names.py so the monthly job, the migration and this script
cannot disagree:

- read DECLARATIONS, never mentions (OPEN_WORK item 6b)
- F&M period rule (START date's month — cycles end on the 1st of next month)
  is deterministic code, never the model
- 4 cross-checks flag rather than rename: holder vs configured entity,
  declared account vs the folder it sits in, account tokens in the filename,
  and a confidence threshold
- resolve_collisions / _resolve_ids_upfront / execute_renames from the
  migration: never rename into ambiguity, ids bound pre-state, reversible
- every rename records Drive file id + original name; nothing is deleted

Dry-run is the default and writes a JSON proposal; a HUMAN must review it
before --execute. The model only READS the document; the filename is assembled
by deterministic code and checked by the invariants.

Cost note: usage_metadata (input/output tokens) is NOT exposed by the shared
helper — core/llm_client.py discards resp.usage_metadata. This script logs the
available proxy (calls, bytes, pages) and flags that true token logging needs a
core/ change (image rebuild) rather than silently pretending.

Usage:
    python ocr-statement-names.py --dir Fairhaven         # dry-run proposal (default)
    python ocr-statement-names.py --limit 5            # smoke test first N OCR files
    python ocr-statement-names.py --execute            # apply ONLY the OCR-derived RENAMEs
    python ocr-statement-names.py --confidence 0.7     # raise the confidence threshold
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent

_spec = importlib.util.spec_from_file_location(
    "_migrate_statements", SCRIPT_DIR / "migrate-statement-names.py")
_mig = importlib.util.module_from_spec(_spec)
sys.modules["_migrate_statements"] = _mig
_spec.loader.exec_module(_mig)

extract_text     = _mig.extract_text
account_from_declaration = _mig.account_from_declaration
resolve_collisions  = _mig.resolve_collisions
_resolve_ids_upfront = _mig._resolve_ids_upfront
execute_renames  = _mig.execute_renames
_to_drive_rel    = _mig._to_drive_rel
configured_folders = _mig.configured_folders
CONFIG           = _mig.CONFIG

# Bump when the Gemini extraction contract changes — part of the (future) OCR
# cache key so a stale verdict can never be re-served, same as the migration's
# DERIVATION_VERSION.
OCR_VERSION = "v1"

DEFAULT_CONFIDENCE = 0.5  # below this -> AMBIGUOUS, never renamed (a wrong
                         # name is worse than no name)
_FM_MARKERS = ("farmersmerchantsbank", "fmbank")

# The extraction instructions live in config/prompts (tracked, reviewed like
# code). The migration loaded above has put the repo root on sys.path.
from core.prompts import render  # noqa: E402

SYSTEM_PROMPT = render("bank_statement_ocr_system")


def _pdf_pages(pdf_path: Path) -> int:
    try:
        import fitz
        with fitz.open(str(pdf_path)) as d:
            return d.page_count
    except Exception:
        return 0


def _period_month(period_start: str | None, period_end: str | None,
                  bank_label: str | None) -> tuple:
    """(month_name, year) — F&M named by START month, all others by END."""
    def _parse(iso):
        if not iso:
            return None
        try:
            return datetime.strptime(iso.strip(), "%Y-%m-%d")
        except ValueError:
            return None

    start, end = _parse(period_start), _parse(period_end)
    is_fm = bool(bank_label) and bank_label.lower().startswith(_FM_MARKERS)
    chosen = start if (is_fm and start) else (end or start)
    if not chosen:
        return None, None
    return chosen.strftime("%B"), str(chosen.year)


def resolve_holder_label(account_holder: str | None) -> str | None:
    """Configured entity label for the addressee / Account Holder: line.

    Restricted to configured entity names (never a free-text grab) and
    longest-first, matching the renamer's rule."""
    if not account_holder:
        return None
    upper = account_holder.strip().upper()
    for legal, label in _mig._ren._known_entities():
        if legal.upper() in upper:
            return label
    return None


def _folder_account_token(folder: str) -> str | None:
    m = re.search(r"[xX](\d{4})", folder)
    return m.group(1) if m else None


def _filename_account_tokens(name: str) -> set[str]:
    fname_accts = re.findall(r"[xX]{4,}(\d{4})|account[_-]?[xX]*(\d{4,})", name)
    return {g for t in fname_accts for g in t if g}


def _ocr_signature(declared_account, holder_label, month, year, name) -> str:
    """Identity for OCR-derived records used by resolve_collisions."""
    sig = "|".join(str(v) for v in (declared_account, holder_label, month,
                                    year, name))
    return hashlib.sha256(sig.encode("utf-8")).hexdigest()


def ocr_one(pdf_path: Path, entry: dict) -> dict:
    """Fire Gemini at one PDF and return the RAW extraction record."""
    from core.gemini_helper import call_gemini_with_documents

    data = pdf_path.read_bytes()
    rec = {
        "file": entry["path"], "folder": entry["folder"], "name": entry["name"],
        "size_bytes": len(data), "pages": _pdf_pages(pdf_path),
        "method": f"gemini-native-pdf ({OCR_VERSION})",
        "declared_account": None, "account_holder": None,
        "period_start": None, "period_end": None, "quotes": None,
        "confidence": None, "error": None,
    }
    user = render("bank_statement_ocr_user", filename=entry["name"])
    try:
        parsed = call_gemini_with_documents(SYSTEM_PROMPT, user,
                                            [(data, "application/pdf")])
    except Exception as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"
        return rec
    if not parsed:
        rec["error"] = "no Gemini response"
        return rec
    rec.update(
        declared_account=parsed.get("declared_account"),
        account_holder=parsed.get("account_holder"),
        period_start=parsed.get("period_start"),
        period_end=parsed.get("period_end"),
        quotes=parsed.get("quotes"),
        confidence=parsed.get("confidence"),
    )
    return rec


def build_ocr_record(raw: dict, ambiguous_names: frozenset,
                     confidence_threshold: float = DEFAULT_CONFIDENCE) -> dict:
    """Turn one Gemini extraction into a migration-shaped audit record.

    Applies the cross-checks (holder vs configured entity, declared account vs
    folder, filename account tokens, confidence) and assembles the canonical
    name with deterministic code only.
    """
    folder, name = raw["folder"], raw["name"]
    base = {"path": raw["file"], "folder": folder, "name": name,
            "method": raw["method"], "size_bytes": raw["size_bytes"],
            "pages": raw.get("pages"), "confidence": raw.get("confidence"),
            "quotes": raw.get("quotes")}

    if name in ambiguous_names:
        base.update(status="AMBIGUOUS",
                    reason=("another file in this folder differs only by "
                            "capitalisation; Drive resolves paths "
                            "case-insensitively so this file cannot be read "
                            "reliably by path — rename one of the pair by hand"))
        return base
    if raw.get("error"):
        base.update(status="UNREADABLE", reason=f"gemini: {raw['error']}")
        return base

    # Resolve the declared account through the shared resolver (reconstruct the
    # declaration line the scanner expects — same digit matching, so the OCR
    # path and the migration cannot disagree).
    bank, map_entity, acct, cfg_dir = account_from_declaration(
        f"Account Number: {raw['declared_account']}"
        if raw.get("declared_account") else "")
    holder_label = resolve_holder_label(raw.get("account_holder"))
    month, year = _period_month(raw.get("period_start"), raw.get("period_end"),
                                bank)

    missing = [n for n, v in
               (("account", acct), ("entity", holder_label or map_entity),
                ("period", month))
               if not v]
    if missing:
        base.update(status="UNPARSEABLE",
                    reason=f"could not derive: {', '.join(missing)}",
                    account=raw["declared_account"],
                    holder=raw["account_holder"])
        return base

    confidence = raw.get("confidence")
    if confidence is None or confidence < confidence_threshold:
        base.update(status="AMBIGUOUS", account=acct, entity=holder_label,
                    reason=f"confidence {confidence} below threshold "
                           f"{confidence_threshold}")
        return base

    # Cross-check 1: holder vs the declared account's configured entity.
    if map_entity and holder_label and holder_label != map_entity:
        base.update(status="AMBIGUOUS", account=acct, entity=holder_label,
                    reason=(f"document reads as '{holder_label}' but the "
                            f"declared account {acct} is configured to "
                            f"'{map_entity}'"))
        return base

    # Cross-check 2: declared account vs the folder it sits in.
    folder_token = _folder_account_token(folder)
    acct_digits = re.sub(r"\D", "", acct)
    if folder_token and not acct_digits.endswith(folder_token):
        base.update(status="AMBIGUOUS", account=acct, entity=holder_label,
                    reason=(f"folder names account x{folder_token} but the "
                            f"document declares {acct}"))
        return base

    # Cross-check 3: account tokens in the ORIGINAL filename must not
    # contradict the declared account.
    fname_tokens = _filename_account_tokens(name)
    if fname_tokens and not any(
            acct_digits.endswith(t) or t.endswith(acct_digits[-4:])
            for t in fname_tokens):
        base.update(status="AMBIGUOUS", account=acct, entity=holder_label,
                    reason=(f"filename names account {sorted(fname_tokens)} "
                            f"but the document declares {acct}"))
        return base

    entity = holder_label or map_entity
    canonical = f"{bank}_{_mig._ren.STATEMENT_LABEL}_{entity}_{acct}_{month}_{year}.pdf"
    base.update(bank=bank, entity=entity, account=acct,
                month=month, year=year, canonical=canonical,
                target=f"{folder}/{canonical}",
                configured_dir=_to_drive_rel(cfg_dir) or None,
                text_hash=_ocr_signature(acct, entity, month, year, name))
    base["status"] = "OK" if name == canonical else "RENAME"
    if base.get("configured_dir") and folder != base["configured_dir"]:
        base["misplaced"] = True
    return base


def main() -> int:
    ap = argparse.ArgumentParser(
        description="OCR unnamed statement PDFs with Gemini and propose names "
                    "(reuses migrate-statement-names.py guards; dry-run default)")
    ap.add_argument("--execute", action="store_true",
                    help="apply OCR-derived RENAME items (default is dry-run)")
    ap.add_argument("--dir", default=None,
                    help="only folders whose path contains this substring")
    ap.add_argument("--limit", type=int, default=None,
                    help="stop after OCRing N files (smoke test)")
    ap.add_argument("--confidence", type=float, default=DEFAULT_CONFIDENCE,
                    help="minimum model confidence to accept a derivation")
    _out = SCRIPT_DIR.parent.parent.parent / "config" / "local" / "statement-migration"
    ap.add_argument("--report", default=str(_out / "ocr-proposal.json"))
    args = ap.parse_args()

    threshold = args.confidence

    store = _mig._get_store()
    folders = configured_folders()
    if args.dir:
        folders = [f for f in folders if args.dir.lower() in f.lower()]
    print(f"Auditing {len(folders)} folder(s)")

    records: list[dict] = []
    cost = Counter()   # calls/bytes/pages cost proxy
    try:
        for folder in folders:
            try:
                files = store.list_files(folder, "*.pdf")
            except Exception as exc:
                print(f"  ⚠  cannot list {folder}: {exc}")
                continue
            print(f"\n📁 {folder} — {len(files)} PDF(s)")
            collisions = _mig.case_collisions(files)
            for entry in files:
                # Count Gemini CALLS, not records — SKIPs for readable files
                # must not eat the smoke-test budget. And stop by falling
                # through rather than returning: the collision pass and the
                # --report JSON must still run, or a limited run leaves no
                # reviewable artifact (same pattern as
                # migrate-statement-names.py).
                if args.limit is not None and cost["calls"] >= args.limit:
                    raise StopIteration
                path = entry["path"]
                e = {"path": path, "folder": folder, "name": entry["name"],
                     "size": entry.get("size"), "modified": entry.get("modified")}
                if entry["name"] in collisions:
                    rec = {"path": path, "folder": folder, "name": entry["name"],
                           "status": "AMBIGUOUS",
                           "reason": ("another file here differs only by "
                                      "capitalisation — cannot be read by path; "
                                      "rename one of the pair by hand first")}
                    print(f"  ⚠ [{rec['status']:<11}] {entry['name']}  ({rec['reason']})")
                    records.append(rec)
                    continue

                # Readable files belong to the migration; this script only OCRs
                # the image-only / unparseable class. Reuse the migration's own
                # classification so the two tools agree on the set.
                tmp = None
                try:
                    tmp = store.download_to_temp(path)
                    text = extract_text(tmp)
                except Exception as exc:
                    records.append({"path": path, "folder": folder,
                                    "name": entry["name"], "status": "UNREADABLE",
                                    "reason": f"download/extract failed: {exc}"})
                    continue
                finally:
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)

                if text.strip():
                    try:
                        mig_rec = _mig.analyze_file(store, e, cache={})
                    except Exception as exc:
                        mig_rec = {"status": "UNPARSEABLE",
                                   "reason": f"analyze failed: {exc}"}
                    if mig_rec["status"] != "UNPARSEABLE":
                        records.append({"path": path, "folder": folder,
                                        "name": entry["name"], "status": "SKIP",
                                        "reason": ("readable — handled by "
                                                   "migrate-statement-names.py")})
                        print(f"  = [{mig_rec['status']:<8}] {entry['name']}  "
                              f"(skip: readable)")
                        continue
                    # readable but unparseable → falls through to Gemini

                tmp2 = None
                try:
                    tmp2 = store.download_to_temp(path)
                    raw = ocr_one(tmp2, e)
                except Exception as exc:
                    raw = {"file": path, "folder": folder, "name": entry["name"],
                           "size_bytes": 0, "pages": 0,
                           "method": "gemini-native-pdf",
                           "declared_account": None, "account_holder": None,
                           "period_start": None, "period_end": None,
                           "quotes": None, "confidence": None,
                           "error": f"{type(exc).__name__}: {exc}"}
                finally:
                    if tmp2 is not None:
                        tmp2.unlink(missing_ok=True)

                rec = build_ocr_record(raw, frozenset(), threshold)
                records.append(rec)
                cost["calls"] += 1
                cost["bytes"] += raw.get("size_bytes") or 0
                cost["pages"] += raw.get("pages") or 0
                detail = rec.get("canonical") or rec.get("reason", "")
                print(f"  {'→' if rec['status'] == 'RENAME' else '⚠'} "
                      f"[{rec['status']:<11}] {entry['name']}"
                      + (f"  ⇒  {detail}" if rec["status"] == "RENAME"
                         else f"  ({detail})" if rec["status"] not in ("OK",) else ""))
    except StopIteration:
        print(f"\n(--limit {args.limit} reached)")

    pre = {id(r): r["status"] for r in records}
    resolve_collisions(records)
    downgraded = [r for r in records if pre[id(r)] != r["status"]]
    if downgraded:
        print("\nCollision resolution (statuses above were provisional):")
        for r in downgraded:
            print(f"  ⚠ [{r['status']:<9}] {r['name']}  ({r['reason']})")

    if args.execute:
        print("\nBinding file ids to the pre-rename state …")
        _resolve_ids_upfront(store, records)
        n = sum(1 for r in records if r["status"] == "RENAME")
        print(f"\nExecuting {n} OCR-derived rename(s) …")
        execute_renames(store, records)

    counts = Counter(r["status"] for r in records)
    print("\n──────── summary ────────")
    for status in ("OK", "RENAME", "BLOCKED", "AMBIGUOUS", "DUPLICATE",
                   "CONFLICT", "UNPARSEABLE", "UNREADABLE", "SKIP"):
        if counts.get(status):
            print(f"  {status:<11} {counts[status]}")
    if cost.get("calls"):
        print(f"  Gemini calls  : {cost['calls']}  "
              f"({cost['bytes']:,} bytes, {cost['pages']} pages)")
        print("  (cost proxy — token usage_metadata is not exposed by the "
              "shared helper; see docstring)")
    if not args.execute and counts.get("RENAME"):
        print("\nDry-run only — nothing was changed. A HUMAN must review the "
              "proposal above and in --report. Re-run with --execute to apply "
              "the OCR-derived RENAME items. DUPLICATE/CONFLICT/AMBIGUOUS/"
              "UNPARSEABLE always need a human and are never touched.")
    report = {"ocr_version": OCR_VERSION,
              "confidence_threshold": threshold,
              "cost_proxy": dict(cost),
              "records": records}
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(json.dumps(report, indent=1))
    print(f"\nFull proposal: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
