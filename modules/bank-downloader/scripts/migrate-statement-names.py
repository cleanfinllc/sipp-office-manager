#!/usr/bin/env python3
"""
migrate-statement-names.py — one-off statement archive migration (OPEN_WORK item 6)
====================================================================================

Audits every PDF in the configured Drive ``statements_dir`` folders against the
naming convention, deriving the truth from the **extracted text** (never the
current filename):

    <Bank>_BankStatement_<Entity>_<AccountNumber>_<Month>_<Year>.pdf

Two archive-wide defects motivate this (see docs/internal/OPEN_WORK.md item 6 and the
2026-08-07 item-1 investigation):

- ~540 of 637 files predate the convention entirely (``statement_2024_12.pdf``).
- The F&M files that DO match the convention are systematically shifted one
  month forward: they were filed under the old end-date period rule, and F&M
  cycles end on the 1st of the next month — so the January statement
  (1/01–2/1) is named February, February (2/02–3/1) is named March, and the
  true March statement (3/02–3/31) collided into ``..._March_2026_2.pdf``.

Everything is derived with the SAME functions the production renamer uses
(``rename-statements.py``: extract_text / account_from_declaration /
dominant_entity / find_period), so the migration converges on exactly the names
the monthly job would produce today. The declaration-based derivation LIVES in
``rename-statements.py`` (OPEN_WORK item 6b) — this migration imports it from
there rather than re-defining it, so the two can never disagree again.

Dry-run is the default and writes a JSON report; nothing on Drive is touched.
``--execute`` performs ONLY the unambiguous renames — duplicates, conflicts and
unparseable files are always left for a human, and nothing is ever deleted.

Usage:
    python migrate-statement-names.py                         # dry-run, all folders
    python migrate-statement-names.py --dir Fairhaven            # folders matching substring
    python migrate-statement-names.py --limit 20              # first N files (smoke test)
    python migrate-statement-names.py --execute               # apply RENAME items only
    python migrate-statement-names.py --report out.json --cache cache.json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections import Counter
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent

# rename-statements.py has a dash in its name; load it the way the tests do.
_spec = importlib.util.spec_from_file_location(
    "_rename_statements", SCRIPT_DIR / "rename-statements.py")
_ren = importlib.util.module_from_spec(_spec)
sys.modules["_rename_statements"] = _ren
_spec.loader.exec_module(_ren)

# Everything period/entity/account-related comes from the production renamer —
# one source of truth, so the migration and the monthly job cannot disagree.
# The declaration-based derivation now LIVES in rename-statements.py; the
# migration only imports it, and must never re-implement it.
extract_text     = _ren.extract_text
declared_account = _ren.declared_account
declared_holder  = _ren.declared_holder
account_from_declaration = _ren.account_from_declaration
dominant_entity  = _ren.dominant_entity
find_period      = _ren.find_period
_text_hash       = _ren._text_hash
_to_drive_rel    = _ren._to_drive_rel
_get_store       = _ren._get_store
CONFIG           = _ren.CONFIG


# ── Strict derivation ────────────────────────────────────────────────────────
#
# The declaration-based derivation (declared_account / declared_holder /
# account_from_declaration / dominant_entity, plus the declaration regexes)
# LIVES IN rename-statements.py — the production renamer and this migration
# import it from there, one source of truth (OPEN_WORK item 6b). It reads
# DECLARATIONS, not MENTIONS:
#
#   "Other Debits  03/21/2024  Transfer To 201173285  $2,000.00"
#
# `201173285` contains `3285`, so the old mention-based find_account() resolved
# a Lakeside SD statement (declared XXXXXX4855) to Maplewood's XXXXXX3285, and a
# `PAYINVOICE BPCT LLC` transaction line made Example Capital's NBKC statements
# resolve to Bayport Port. The 2026-08-07 archive migration renamed ~25
# statements wrong before it was caught and fully reverted; the same defect
# filed Maplewood's escrow March-2025 statement (declared XXXXXX3376) under the
# operating x3285 folder via the monthly job on 2026-05-27.

# Bump whenever account/entity/period derivation changes — it is part of the
# cache key, so a stale verdict from older logic can never be re-served.
#   v1: mention-based (find_account/entity_from_text) — WRONG, see above
#   v2: declaration-based + entity/filename cross-checks
#   v3: + NBKC's "Business Account-XXX3229" form and its "Account Holder:" line
#   v4: derivation moved into rename-statements.py — production job uses it too
DERIVATION_VERSION = "v4"


def configured_folders() -> list[str]:
    """Every distinct Drive-relative statements_dir from bank-config.json."""
    dirs = []
    for bank in CONFIG["banks"].values():
        for acct in bank.get("accounts_to_download", []):
            rel = _to_drive_rel(acct.get("statements_dir", ""))
            if rel and rel not in dirs:
                dirs.append(rel)
    return dirs


def case_collisions(files: list[dict]) -> set[str]:
    """Names in a folder that differ from another name ONLY by case.

    Drive permits them, but its `name='...'` query folds case — so reading such
    a file BY PATH can silently return the other one. That is not theoretical:
    the Maplewood escrow folder holds `SunWestBank_..._January_2026.pdf` (342 KB,
    born-digital) and `SunwestBank_..._January_2026.pdf` (1.0 MB, image-only
    scan). Analysing the second read the FIRST one's bytes, so the two compared
    as "identical text" and the scan was proposed for deletion as a redundant
    copy. It is a distinct document. Flag, never analyse by path.
    """
    seen: dict[str, list[str]] = {}
    for f in files:
        seen.setdefault(f["name"].lower(), []).append(f["name"])
    return {n for group in seen.values() if len(group) > 1 for n in group}


def analyze_file(store, entry: dict, cache: dict, ambiguous_names=frozenset()) -> dict:
    """Return the audit record for one Drive file (from cache when unchanged)."""
    path = entry["path"]
    if entry["name"] in ambiguous_names:
        return {"path": path, "folder": path.rsplit("/", 1)[0], "name": entry["name"],
                "status": "AMBIGUOUS",
                "reason": ("another file in this folder has the same name but "
                           "different capitalisation; Drive resolves paths "
                           "case-insensitively so this file cannot be read "
                           "reliably by path — rename one of them by hand")}
    # DERIVATION_VERSION is part of the key: a cached record is only valid for
    # the logic that produced it. Without it, changing the derivation (as the
    # 2026-08-07 declaration-based fix did) silently re-serves verdicts computed
    # by the old, buggy code for every file whose bytes did not change.
    cache_key = (f"{DERIVATION_VERSION}|{path}|{entry.get('size')}"
                 f"|{entry.get('modified')}")
    if cache_key in cache:
        return cache[cache_key]

    rec = {"path": path, "folder": path.rsplit("/", 1)[0], "name": entry["name"]}
    tmp = None
    try:
        tmp = store.download_to_temp(path)
        text = extract_text(tmp)
    except Exception as exc:
        rec.update(status="UNREADABLE", reason=f"download/extract failed: {exc}")
        return rec   # deliberately NOT cached — a transient error should retry
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

    if not text.strip():
        rec.update(status="UNREADABLE", reason="no extractable text (scanned image?)")
        cache[cache_key] = rec
        return rec

    rec["text_hash"] = _text_hash(text)
    # Declaration-based, never mention-based — see the block comment above.
    bank, map_entity, acct, cfg_dir = account_from_declaration(text)
    entity = dominant_entity(text) or map_entity
    month, year = find_period(text)

    missing = [n for n, v in
               (("account", acct), ("entity", entity), ("period", month))
               if not v]
    if missing:
        rec.update(status="UNPARSEABLE",
                   reason=f"could not derive: {', '.join(missing)}")
        cache[cache_key] = rec
        return rec

    # Cross-check: the account's configured entity must agree with the entity
    # the document is dominated by. Disagreement means one of the two readings
    # is wrong, and renaming on a coin-flip is how a Lakeside SD statement ends
    # up carrying Maplewood's account number. Flag for a human instead.
    if map_entity and entity and entity != map_entity:
        rec.update(status="AMBIGUOUS", account=acct, entity=entity,
                   reason=(f"document reads as '{entity}' but the declared "
                           f"account {acct} is configured to '{map_entity}'"))
        cache[cache_key] = rec
        return rec

    # Cross-check 2: where the ORIGINAL filename names an account, it must not
    # contradict the declared one.
    fname_accts = set(re.findall(r"[xX]{4,}(\d{4})|account[_-]?[xX]*(\d{4,})",
                                 rec["name"]))
    toks = {g for t in fname_accts for g in t if g}
    if toks:
        d = re.sub(r"\D", "", acct)
        if not any(d.endswith(t) or t.endswith(d[-4:]) for t in toks):
            rec.update(status="AMBIGUOUS", account=acct, entity=entity,
                       reason=(f"filename names account {sorted(toks)} but the "
                               f"document declares {acct}"))
            cache[cache_key] = rec
            return rec

    canonical = f"{bank}_{_ren.STATEMENT_LABEL}_{entity}_{acct}_{month}_{year}.pdf"
    rec.update(bank=bank, entity=entity, account=acct,
               month=month, year=year, canonical=canonical,
               target=f"{rec['folder']}/{canonical}",
               configured_dir=_to_drive_rel(cfg_dir) or None)
    rec["status"] = "OK" if entry["name"] == canonical else "RENAME"
    # The file may also sit outside its account's configured folder — worth a
    # note, but this migration renames in place; it does not relocate.
    if rec["configured_dir"] and rec["folder"] != rec["configured_dir"]:
        rec["misplaced"] = True
    cache[cache_key] = rec
    return rec


def resolve_collisions(records: list[dict]) -> None:
    """Downgrade RENAMEs whose target is contested.

    Two files proposing the same target (or a target that is an existing OK
    file) are only safe when their extracted text is identical — then the extra
    copies are DUPLICATEs (reported, never deleted). Different text on the same
    target is a CONFLICT for a human. Ordering: the file already carrying the
    canonical name keeps it; otherwise the first-listed wins the RENAME slot.
    """
    by_target: dict[str, list[dict]] = {}
    for r in records:
        if r.get("target"):
            by_target.setdefault(r["target"], []).append(r)

    for target, group in by_target.items():
        if len(group) == 1:
            continue
        group.sort(key=lambda r: (r["status"] != "OK", r["path"]))
        keeper = group[0]
        for other in group[1:]:
            if other["text_hash"] == keeper["text_hash"]:
                other["status"] = "DUPLICATE"
                other["reason"] = (f"identical text to {keeper['path']} — "
                                   "redundant copy; review before any delete")
            else:
                other["status"] = "CONFLICT"
                other["reason"] = (f"same target as {keeper['path']} but "
                                   "different text — human decision needed")

    # Second pass: a RENAME may target a name that will STILL be occupied after
    # execution — a file that is not moving (DUPLICATE/CONFLICT/UNPARSEABLE/
    # UNREADABLE) keeps its current name, and Drive happily allows two files
    # with one name in a folder, which is exactly the ambiguity this migration
    # exists to remove. Seen live on Fairhaven x1333: February_2026.pdf was
    # downgraded to DUPLICATE (it is a re-render of January), so it stays put —
    # and March_2026.pdf → February_2026.pdf would have created a second
    # February file beside it. Those renames are BLOCKED until the occupying
    # file is dealt with; re-run after resolving and they proceed.
    occupied = {r["path"] for r in records if r["status"] not in ("RENAME",)}
    for r in records:
        if r["status"] == "RENAME" and r["target"] in occupied:
            r["status"] = "BLOCKED"
            r["reason"] = (f"target name is kept by {r['target']} (not being "
                           "renamed) — resolve that file first, then re-run")


def _resolve_ids_upfront(store, records: list[dict]) -> None:
    """Bind every RENAME to a Drive file **id** before any rename happens.

    This is load-bearing, not an optimisation. The month-shift renames form
    chains — February→January, March→February, March_2→March — so the moment
    the first one lands, two files in that folder share a name. Drive permits
    that, and `_get_file_id()` resolves by NAME, returning `files[0]` of an
    unordered list: the second rename could then pick up the file the first
    one just renamed and stamp the March statement as January. Resolving all
    ids against the pre-migration state makes the ordering irrelevant.

    A name that is ALREADY ambiguous (two files, one name, before we start) is
    refused — we cannot tell which document the audit record describes.
    """
    for r in records:
        if r["status"] != "RENAME":
            continue
        folder, name = r["path"].rsplit("/", 1)
        try:
            folder_id = store._resolve(folder)
            resp = store._svc.files().list(
                q=(f"'{folder_id}' in parents and name='{name}' "
                   f"and mimeType!='application/vnd.google-apps.folder' "
                   f"and trashed=false"),
                fields="files(id)", pageSize=3, **store._list_kwargs(),
            ).execute()
            files = resp.get("files", [])
        except Exception as exc:
            r["status"] = "BLOCKED"
            r["reason"] = f"could not resolve file id: {exc}"
            continue
        if len(files) != 1:
            r["status"] = "BLOCKED"
            r["reason"] = (f"{len(files)} files already share this name in the "
                           "folder — cannot tell which one this record describes")
            continue
        r["file_id"] = files[0]["id"]


def execute_renames(store, records: list[dict]) -> None:
    """Apply RENAME records only, by pre-resolved file id.

    gdrive fast path: metadata rename (keeps the file id, revision history and
    any sharing). Fallback for stores without a Drive service: copy → verify →
    delete, in that order, so a failed copy never loses the original.
    """
    for r in records:
        if r["status"] != "RENAME":
            continue
        try:
            file_id = r.get("file_id")
            if file_id and hasattr(store, "_svc"):
                store._svc.files().update(
                    fileId=file_id, body={"name": r["canonical"]},
                    fields="id", supportsAllDrives=True,
                ).execute()
            else:
                data = store.read_bytes(r["path"])
                store.write_bytes(r["target"], data)
                if not store.exists(r["target"]):
                    raise RuntimeError("copy did not land; original untouched")
                store.delete(r["path"])
            r["executed"] = True
            print(f"  ✓ {r['name']}  →  {r['canonical']}")
        except Exception as exc:
            r["executed"] = False
            r["execute_error"] = str(exc)
            print(f"  ✗ {r['name']}: {exc}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Statement archive naming audit/migration")
    ap.add_argument("--execute", action="store_true",
                    help="apply RENAME items (default is dry-run)")
    ap.add_argument("--dir", default=None,
                    help="only folders whose path contains this substring")
    ap.add_argument("--limit", type=int, default=None,
                    help="stop after analyzing N files (smoke test)")
    # Default output lives under gitignored config/local/ — the report carries
    # real entity names and account numbers, and SCRIPT_DIR is git-tracked, so
    # a default there would invite committing business data.
    _out = SCRIPT_DIR.parent.parent.parent / "config" / "local" / "statement-migration"
    ap.add_argument("--report", default=str(_out / "report.json"))
    ap.add_argument("--cache",  default=str(_out / "cache.json"))
    args = ap.parse_args()

    cache_path = Path(args.cache)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}

    store = _get_store()
    folders = configured_folders()
    if args.dir:
        folders = [f for f in folders if args.dir.lower() in f.lower()]
    print(f"Auditing {len(folders)} folder(s)")

    records: list[dict] = []
    try:
        for folder in folders:
            try:
                files = store.list_files(folder, "*.pdf")
            except Exception as exc:
                print(f"  ⚠  cannot list {folder}: {exc}")
                continue
            print(f"\n📁 {folder} — {len(files)} PDF(s)")
            collisions = case_collisions(files)
            if collisions:
                print(f"  ⚠  {len(collisions)} file(s) here differ only by "
                      f"capitalisation — cannot be read reliably by path")
            for entry in files:
                if args.limit is not None and len(records) >= args.limit:
                    raise StopIteration
                rec = analyze_file(store, entry, cache, collisions)
                records.append(rec)
                tag = {"OK": "  =", "RENAME": "  →"}.get(rec["status"], "  ⚠")
                detail = rec.get("canonical") or rec.get("reason", "")
                print(f"{tag} [{rec['status']:<11}] {rec['name']}"
                      + (f"  ⇒  {detail}" if rec["status"] == "RENAME" else
                         f"  ({detail})" if rec["status"] not in ("OK",) else ""))
    except StopIteration:
        print(f"\n(--limit {args.limit} reached)")
    finally:
        cache_path.write_text(json.dumps(cache, indent=1))

    pre = {id(r): r["status"] for r in records}
    resolve_collisions(records)
    downgraded = [r for r in records if pre[id(r)] != r["status"]]
    if downgraded:
        print("\nCollision resolution (statuses above were provisional):")
        for r in downgraded:
            print(f"  ⚠ [{r['status']:<9}] {r['name']}  ({r['reason']})")

    if args.execute:
        print("\nBinding file ids to the pre-migration state …")
        _resolve_ids_upfront(store, records)
        for r in records:
            if r["status"] == "BLOCKED" and "share this name" in r.get("reason", ""):
                print(f"  ⚠ BLOCKED {r['name']}: {r['reason']}")
        print(f"\nExecuting {sum(1 for r in records if r['status'] == 'RENAME')} rename(s) …")
        execute_renames(store, records)

    counts = Counter(r["status"] for r in records)
    print("\n──────── summary ────────")
    for status in ("OK", "RENAME", "BLOCKED", "AMBIGUOUS", "DUPLICATE",
                   "CONFLICT", "UNPARSEABLE", "UNREADABLE"):
        if counts.get(status):
            print(f"  {status:<11} {counts[status]}")
    misplaced = sum(1 for r in records if r.get("misplaced"))
    if misplaced:
        print(f"  (also {misplaced} file(s) outside their configured folder — see report)")
    if not args.execute and counts.get("RENAME"):
        print("\nDry-run only — nothing was changed. Re-run with --execute to apply "
              "the RENAME items above. DUPLICATE/CONFLICT/UNPARSEABLE always need "
              "a human and are never touched.")

    Path(args.report).write_text(json.dumps(records, indent=1))
    print(f"\nFull report: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
