"""
step5_audit.py — Step 5 of the AP Checker: the weekly filing audit.

Nothing checked how the filing steps' answers fit together. Step 4 asked Gemini
for a folder one invoice at a time, so one vendor's bills scattered across
folders (some named after our own LLCs), and the review queue's dismissals were
final, so a real bill dismissed as a "payment notice" was never seen again. The
audit is the second look. It runs on the scheduled full ap_checker run
(Monday) and on ``run-ap-checker.py --audit-only``.

Code finds the suspects; the model is asked only about them; a person decides:

  unrouted        an approved bill step 4 could not place (``_Unrouted``)
  vendor_split    one vendor's filed bills sit in more than one folder (an
                  O&M vendor filed per site is correct; one with bills OUTSIDE
                  its per-site folders is flagged for a person, because the
                  O&M cost scan reads only the per-site folders)
  entity_folder   a vendor's bills sit in a folder named after OUR entity
  new_vendor      a folder a new vendor's first filing chose, to confirm
  dismissed_bill  a dismissed document the model reads as a bill we owe
  review_bill     the same, for a document still in the review queue

Every finding is a PROPOSAL in ``filing_audit_findings``. Nothing is moved,
restored or registered until a person approves it on the dashboard
(``apply_finding``). A rejected finding is never raised again; an open one the
next run no longer sees is marked ``resolved``. Screened documents the model
does not think are bills are stored ``cleared`` so each is asked about once.

Vendor folders are recorded in ``vendor_folder_registry`` (folder_registry.py):
the audit seeds it from history where a vendor's filed bills already agree on
one folder, and an approved finding confirms the vendor's folder.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import structlog

from _common import (
    ACTIVE_STATUSES, FILED_STATUSES, SET_ASIDE_STATUSES, extract_pdf_text, find_duplicate, get_or_default_store,
    normalize_vendor_key, safe_filename, sql_in,
)
from folder_registry import (
    CONTROL_FOLDERS, OM_PREFIX, forget, is_site_folder, load_registry, record,
)

logger = structlog.get_logger(__name__)

STRUCTURAL_KINDS = ("unrouted", "vendor_split", "entity_folder", "new_vendor")
BILL_KINDS = ("dismissed_bill", "review_bill")

#: Defaults; ap-config.json ``audit`` overrides each.
DEFAULTS = {
    "lookback_days": 365,       # dismissed/review documents older than this are left alone
    "max_screens": 40,          # model reads per run (the backlog drains over weeks)
    "min_bill_confidence": 0.8,  # below this a "yes" is cleared, not proposed
}

_AR_CLASSES = ("ar_invoice", "ar_remittance")
_SCREEN_CLASSES = ("payment_notice", "non_pdf_invoice", "invoice")
_INVOICE_WORDS = re.compile(r"invoice|\bbill\b|\binv\s*[#_.\-]?\s*\d|statement", re.IGNORECASE)
_PDF = re.compile(r"\.pdf$", re.IGNORECASE)
_OFFICE = re.compile(r"\.(docx|xlsx)$", re.IGNORECASE)


@dataclass
class Finding:
    kind: str
    fingerprint: str
    summary: str
    vendor_key: str | None = None
    invoice_ids: list[int] = field(default_factory=list)
    proposal: dict = field(default_factory=dict)
    evidence: dict = field(default_factory=dict)
    status: str = "open"


def audit_settings(config: dict) -> dict:
    out = dict(DEFAULTS)
    out.update({k: v for k, v in (config.get("audit") or {}).items() if k in DEFAULTS})
    return out


# ── Inputs ────────────────────────────────────────────────────────────────────

def _entities() -> tuple[str, list[str]]:
    """(parent company, project-company names) — the bill-to side."""
    from step1_fetch import _our_entities
    parent, _domain, llcs = _our_entities()
    return parent, llcs


def entity_keys(parent: str, llcs: list[str]) -> set[str]:
    return {k for k in (normalize_vendor_key(n) for n in [parent, *llcs]) if k}


def folder_of(path: str | None, invoices_root: str) -> str | None:
    """The top-level filing folder of a filed path, or None (inbox, control)."""
    if not path:
        return None
    root = invoices_root.rstrip("/") + "/"
    if not path.startswith(root):
        return None
    parts = path[len(root):].split("/")
    if len(parts) < 2 or parts[0] in CONTROL_FOLDERS or parts[0].startswith("_"):
        return None
    return parts[0]


def _filing_folders(store, invoices_root: str) -> list[str]:
    try:
        names = [f["name"] for f in store.list_folders(invoices_root)]
    except Exception as exc:
        logger.warning("audit: could not list filing folders under %s: %s", invoices_root, exc)
        return []
    return sorted(n for n in names if n not in CONTROL_FOLDERS and not n.startswith("_"))


def _existing_findings(conn) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT id, fingerprint, kind, status, proposal, invoice_ids FROM filing_audit_findings"
    ).fetchall()
    out = {}
    for r in rows:
        d = dict(r)
        if isinstance(d.get("proposal"), str):
            d["proposal"] = json.loads(d["proposal"] or "{}")
        out[d["fingerprint"]] = d
    return out


# ── The model's two questions ─────────────────────────────────────────────────

def propose_folder(vendor: str, descriptions: list[str], folders: list[str],
                   parent: str, llcs: list[str]) -> tuple[str | None, str]:
    """(folder, reason) for every bill of `vendor`; (None, reason) when unsure.

    A name the model returns is used only if it is not one of our entities and
    is a usable folder name; one that matches an existing folder after
    normalisation becomes that folder.
    """
    from core.gemini_helper import call_gemini_json
    from core.prompts import render

    system = render("ap_filing_folder_propose_system",
                    entity_list="\n".join(f"    {n}" for n in [parent, *llcs] if n))
    user = render("ap_filing_folder_propose_user", vendor=vendor,
                  descriptions="\n".join(f"  - {d}" for d in descriptions[:12]) or "  (none)",
                  folder_list="\n".join(f"  - {f}" for f in folders) or "  (none)")
    result = call_gemini_json(system, user, retries=1)
    if result is None:
        return None, "model unavailable"
    return validate_folder_name(result.get("folder"), folders, parent, llcs,
                                reason=str(result.get("reason") or "")[:200])


def validate_folder_name(name, folders: list[str], parent: str, llcs: list[str],
                         reason: str = "") -> tuple[str | None, str]:
    """(usable folder, reason) or (None, why not)."""
    name = " ".join(str(name or "").split())
    if not name:
        return None, reason or "no folder proposed"
    if safe_filename(name) != name or len(name) < 3 or len(name) > 100:
        return None, f"unusable folder name {name!r}"
    if name in CONTROL_FOLDERS or name.startswith("_"):
        return None, f"{name!r} is a control folder"
    if is_site_folder(name):
        return None, f"{name!r} is one site's O&M folder, not a vendor folder"
    if normalize_vendor_key(name) in entity_keys(parent, llcs):
        return None, f"{name!r} is one of our own entities"
    by_key = {normalize_vendor_key(f): f for f in folders}
    return by_key.get(normalize_vendor_key(name), name), reason


def _document_text(store, row: dict) -> str:
    path = row.get("inbox_path") or row.get("filed_path") or ""
    if not path:
        return ""
    try:
        raw = store.read_bytes(path)
    except Exception as exc:
        logger.warning("audit: could not read %s: %s", path, exc)
        return ""
    if _PDF.search(path):
        return extract_pdf_text(raw, max_pages=3, max_chars=5000)
    if _OFFICE.search(path):
        from step1_fetch import _office_text
        return _office_text(raw, max_chars=5000)
    return ""


def screen_document(row: dict, text: str, parent: str, llcs: list[str]) -> dict | None:
    """The model's verdict on one set-aside document, or None if unavailable."""
    from core.gemini_helper import call_gemini_json
    from core.prompts import render

    system = render("ap_filing_bill_screen_system", parent=parent or "(our company)",
                    entity_list="\n".join(f"    {n}" for n in llcs) or "    (none)")
    user = render("ap_filing_bill_screen_user", sender=row.get("email_sender") or "",
                  subject=row.get("email_subject") or "",
                  filename=row.get("attachment_filename") or "", text=text[:5000])
    return call_gemini_json(system, user, retries=1)


# ── The checks ────────────────────────────────────────────────────────────────

def _refile_finding(kind, vk, vendor, target, rows_by_folder, reason, entity_folders=()):
    moves = [{"id": i, "from": f} for f, ids in sorted(rows_by_folder.items())
             if f != target for i in ids]
    folders = sorted(rows_by_folder)
    all_ids = sorted(i for ids in rows_by_folder.values() for i in ids)
    if kind == "vendor_split":
        summary = (f"{vendor}: {len(all_ids)} filed bill(s) in {len(folders)} folders "
                   f"({', '.join(folders)}). Proposed: all in '{target}'.")
    else:
        summary = (f"{vendor}: {len(all_ids)} bill(s) in '{folders[0]}', which is named after "
                   f"one of our own entities. Proposed: '{target}'.")
    return Finding(
        kind=kind, vendor_key=vk, invoice_ids=[m["id"] for m in moves],
        fingerprint=f"{kind}:{vk}:{'|'.join(folders)}",
        summary=summary,
        proposal={"action": "refile", "vendor_name": vendor, "folder": target, "moves": moves},
        evidence={"folders": {f: ids for f, ids in rows_by_folder.items()},
                  "entity_folders": sorted(entity_folders), "reason": reason},
    )


def structural_findings(conn, rows, registry, folders, invoices_root, parent, llcs,
                        existing, dry_run=False, ask_model=True):
    """Unrouted bills, split vendors, entity-named folders, new vendors.

    Also seeds the registry with every vendor whose filed history agrees on
    one non-entity folder. Returns (findings, notes).
    """
    ekeys = entity_keys(parent, llcs)
    findings: list[Finding] = []
    notes = Counter()

    def target_for(fp, vk, vendor, descriptions, candidates):
        """Registry folder > a previous finding's target > the model > majority."""
        entry = registry.get(vk)
        if entry and normalize_vendor_key(entry["folder"]) not in ekeys:
            return entry["folder"], f"registry ({entry['status']})"
        prev = existing.get(fp)
        if prev and (prev.get("proposal") or {}).get("folder"):
            return prev["proposal"]["folder"], "previous finding"
        if ask_model:
            folder, why = propose_folder(vendor, descriptions, folders, parent, llcs)
            if folder:
                return folder, f"model: {why}"
            if why == "model unavailable":
                notes["model_unavailable"] += 1
        ok = [f for f in candidates if normalize_vendor_key(f) not in ekeys]
        if ok:
            return Counter(ok).most_common(1)[0][0], "most-used folder"
        return None, "no folder"

    groups: dict[str, dict] = {}
    unrouted: dict[str, dict] = {}
    for r in rows:
        vk = normalize_vendor_key(r.get("vendor_name") or "")
        if not vk or vk in ekeys:
            continue
        desc = " · ".join(str(x) for x in (r.get("description"), r.get("billed_to_llc"),
                                           r.get("attachment_filename")) if x)[:160]
        if r["status"] == "unrouted":
            g = unrouted.setdefault(vk, {"vendor": r["vendor_name"], "ids": [], "desc": []})
            g["ids"].append(r["id"])
            g["desc"].append(desc)
            continue
        if r["status"] not in ("filed", "paid"):
            continue
        folder = folder_of(r.get("filed_path"), invoices_root)
        if not folder:
            continue
        g = groups.setdefault(vk, {"vendor": r["vendor_name"], "by_folder": defaultdict(list),
                                   "desc": [], "all": []})
        g["by_folder"][folder].append(r["id"])
        g["desc"].append(desc)
        g["all"].append(folder)

    for vk, g in sorted(unrouted.items()):
        fp = f"unrouted:{vk}:{'|'.join(map(str, sorted(g['ids'])))}"
        target, why = target_for(fp, vk, g["vendor"], g["desc"], [])
        if not target:
            notes["unrouted_without_target"] += 1
            continue
        findings.append(Finding(
            kind="unrouted", vendor_key=vk, invoice_ids=sorted(g["ids"]), fingerprint=fp,
            summary=f"{g['vendor']}: {len(g['ids'])} approved bill(s) in _Unrouted. "
                    f"Proposed folder: '{target}'.",
            proposal={"action": "refile", "vendor_name": g["vendor"], "folder": target,
                      "moves": [{"id": i, "from": "_Unrouted"} for i in sorted(g["ids"])]},
            evidence={"reason": why}))

    for vk, g in sorted(groups.items()):
        by_folder = dict(g["by_folder"])
        site_folders = sorted(f for f in by_folder if is_site_folder(f))
        if site_folders:
            others = {f: ids for f, ids in by_folder.items() if not is_site_folder(f)}
            if not others:
                continue        # filed per site, as the O&M cost scan expects
            ids = sorted(i for v in others.values() for i in v)
            findings.append(Finding(
                kind="vendor_split", vendor_key=vk, invoice_ids=ids,
                fingerprint=f"vendor_split:{vk}:{'|'.join(sorted(by_folder))}",
                summary=(f"{g['vendor']}: {len(ids)} bill(s) in {', '.join(sorted(others))} "
                         f"while its other bills are filed per site ({len(site_folders)} "
                         f"'{OM_PREFIX}<site>' folder(s)). The O&M cost scan reads only the "
                         f"per-site folders: file each under its site's folder."),
                proposal={"action": "manual", "vendor_name": g["vendor"]},
                evidence={"folders": by_folder, "site_folders": site_folders}))
            continue
        entity_folders = {f for f in by_folder if normalize_vendor_key(f) in ekeys}
        if len(by_folder) == 1 and not entity_folders:
            (only,) = by_folder
            if vk not in registry and not dry_run:
                if record(conn, g["vendor"], only, source="history"):
                    registry[vk] = {"folder": only, "status": "proposed", "vendor_name": g["vendor"]}
                    notes["registry_seeded"] += 1
            continue
        kind = "vendor_split" if len(by_folder) > 1 else "entity_folder"
        fp = f"{kind}:{vk}:{'|'.join(sorted(by_folder))}"
        target, why = target_for(fp, vk, g["vendor"], g["desc"], g["all"])
        if not target:
            notes[f"{kind}_without_target"] += 1
            continue
        findings.append(_refile_finding(kind, vk, g["vendor"], target, by_folder, why,
                                        entity_folders))

    from_filing = {r["vendor_key"] for r in conn.execute(
        "SELECT vendor_key FROM vendor_folder_registry "
        "WHERE status = 'proposed' AND source = 'filing'").fetchall()}
    for vk, entry in sorted(registry.items()):
        if vk not in from_filing:
            continue
        findings.append(Finding(
            kind="new_vendor", vendor_key=vk, fingerprint=f"new_vendor:{vk}:{entry['folder']}",
            summary=f"New vendor {entry['vendor_name']}: its first bill was filed in "
                    f"'{entry['folder']}'. Confirm that folder for every later bill.",
            proposal={"action": "confirm_folder", "vendor_name": entry["vendor_name"],
                      "folder": entry["folder"]}))
    return findings, notes


def bill_candidates(conn, settings: dict, existing: dict, now: datetime) -> list[dict]:
    """Dismissed or review documents worth a second look, newest first."""
    cutoff = (now - timedelta(days=settings["lookback_days"])).date().isoformat()
    rows = conn.execute(
        "SELECT id, status, classification, vendor_name, invoice_number, amount_due, "
        "       attachment_filename, email_subject, email_sender, email_received_at, "
        "       inbox_path, filed_path, error_message "
        f"FROM invoices WHERE status IN {sql_in(SET_ASIDE_STATUSES)} "
        "  AND COALESCE(email_received_at, '') >= ? "
        "ORDER BY email_received_at DESC NULLS LAST, id DESC",
        (cutoff,),
    ).fetchall()
    out = []
    for r in rows:
        r = dict(r)
        if f"bill:{r['id']}" in existing or r.get("classification") in _AR_CLASSES:
            continue
        cls = r.get("classification") or ""
        words = " ".join(str(r.get(k) or "") for k in ("attachment_filename", "email_subject"))
        if cls in _SCREEN_CLASSES or (cls in ("other", "report", "") and _INVOICE_WORDS.search(words)):
            out.append(r)
    return out


def bill_findings(conn, store, candidates, settings, parent, llcs):
    """Ask the model about each candidate. Returns (findings, notes)."""
    findings: list[Finding] = []
    notes = Counter()
    for row in candidates[: settings["max_screens"]]:
        text = _document_text(store, row)
        if not text.strip():
            notes["unreadable"] += 1
            if row.get("classification") != "non_pdf_invoice":
                continue        # nothing to read and nothing suggesting a bill
        verdict = screen_document(row, text, parent, llcs)
        if verdict is None:
            notes["model_unavailable"] += 1
            continue            # not a verdict: asked again next week
        notes["screened"] += 1
        kind = "dismissed_bill" if row["status"] == "dismissed" else "review_bill"
        is_bill = bool(verdict.get("is_bill"))
        confidence = float(verdict.get("confidence") or 0)
        vendor = verdict.get("vendor") or row.get("vendor_name")
        number = verdict.get("invoice_number") or row.get("invoice_number")
        amount = verdict.get("amount") if verdict.get("amount") is not None else row.get("amount_due")
        status, why = "open", str(verdict.get("reason") or "")[:300]
        if not is_bill or confidence < settings["min_bill_confidence"]:
            status = "cleared"
        else:
            twin = find_duplicate(conn, vendor, number, amount, exclude_id=row["id"])
            if twin is None and row.get("attachment_filename"):
                t = conn.execute(
                    "SELECT id, status FROM invoices WHERE attachment_filename = ? "
                    f"AND status IN {sql_in(ACTIVE_STATUSES + ('filed', 'paid'))} AND id <> ?",
                    (row["attachment_filename"], row["id"])).fetchone()
                twin = dict(t) if t else None
            if twin:
                status, why = "cleared", f"already accepted as invoice #{twin['id']} ({twin['status']})"
        to_status = "fetched" if _PDF.search(row.get("inbox_path") or "") else "review"
        amt = f"${float(amount):,.2f}" if isinstance(amount, (int, float)) else "amount unknown"
        findings.append(Finding(
            kind=kind, fingerprint=f"bill:{row['id']}", invoice_ids=[row["id"]],
            vendor_key=normalize_vendor_key(vendor or "") or None, status=status,
            summary=(f"{'Dismissed' if kind == 'dismissed_bill' else 'Review'} #{row['id']} "
                     f"looks like a bill: {vendor or 'unknown vendor'} "
                     f"{('#' + str(number)) if number else ''} {amt}. "
                     f"Proposed: send it back to {to_status}.").replace("  ", " "),
            proposal={"action": "restore", "to_status": to_status},
            evidence={"verdict": verdict, "reason": why,
                      "set_aside_because": (row.get("error_message") or "")[:200],
                      "file": row.get("attachment_filename")}))
    return findings, notes


# ── Persistence ───────────────────────────────────────────────────────────────

def save_findings(conn, findings: list[Finding], structural_seen: set[str]) -> dict:
    """Upsert findings; resolve open ones that no longer apply. Returns counts."""
    counts = Counter()
    for f in findings:
        cur = conn.execute(
            "INSERT INTO filing_audit_findings "
            "  (fingerprint, kind, vendor_key, invoice_ids, summary, proposal, evidence, status) "
            "VALUES (?, ?, ?, ?, ?, ?::jsonb, ?::jsonb, ?) "
            "ON CONFLICT (fingerprint) DO UPDATE SET "
            "  summary = EXCLUDED.summary, proposal = EXCLUDED.proposal, "
            "  evidence = EXCLUDED.evidence, invoice_ids = EXCLUDED.invoice_ids, "
            "  status = CASE WHEN filing_audit_findings.status = 'resolved' THEN 'open' "
            "                ELSE filing_audit_findings.status END, "
            "  updated_at = NOW() "
            "RETURNING (xmax = 0) AS inserted, status",
            (f.fingerprint, f.kind, f.vendor_key, f.invoice_ids, f.summary,
             json.dumps(f.proposal), json.dumps(f.evidence, default=str), f.status),
        )
        r = cur.fetchone()
        if r and r["inserted"]:
            counts[f"new_{r['status']}"] += 1
    # A structural finding the checks no longer produce has been dealt with
    # (filed by hand, folder renamed): it leaves the open list.
    open_rows = conn.execute(
        "SELECT id, fingerprint FROM filing_audit_findings "
        f"WHERE status = 'open' AND kind IN {sql_in(STRUCTURAL_KINDS)}").fetchall()
    for r in open_rows:
        if r["fingerprint"] not in structural_seen:
            conn.execute("UPDATE filing_audit_findings SET status = 'resolved', updated_at = NOW() "
                         "WHERE id = ?", (r["id"],))
            counts["resolved"] += 1
    # A bill finding whose row a person already restored or promoted.
    cur = conn.execute(
        "UPDATE filing_audit_findings f SET status = 'resolved', updated_at = NOW() "
        "FROM invoices i WHERE f.status = 'open' "
        f"AND f.kind IN {sql_in(BILL_KINDS)} AND i.id = f.invoice_ids[1] "
        f"AND i.status NOT IN {sql_in(SET_ASIDE_STATUSES)}")
    counts["resolved"] += max(getattr(cur, "rowcount", 0) or 0, 0)
    return dict(counts)


def run_audit(config: dict, conn=None, store=None, dry_run: bool = False,
              ask_model: bool = True, now: datetime | None = None) -> dict:
    """Run every check and store the findings. Returns a summary dict."""
    from db_init import open_db
    settings = audit_settings(config)
    store = get_or_default_store(store)
    own = conn is None
    if own:
        conn, _d, _t = open_db(config)
    now = now or datetime.now(timezone.utc)
    invoices_root = config["paths"]["invoices_root"]
    try:
        parent, llcs = _entities()
        registry = load_registry(conn)
        existing = _existing_findings(conn)
        folders = _filing_folders(store, invoices_root)
        rows = [dict(r) for r in conn.execute(
            "SELECT id, vendor_name, status, filed_path, billed_to_llc, description, "
            "       attachment_filename FROM invoices "
            f"WHERE status IN {sql_in(FILED_STATUSES)}").fetchall()]

        structural, s_notes = structural_findings(conn, rows, registry, folders, invoices_root,
                                                  parent, llcs, existing, dry_run, ask_model)
        candidates = bill_candidates(conn, settings, existing, now)
        bills, b_notes = (bill_findings(conn, store, candidates, settings, parent, llcs)
                          if ask_model else ([], Counter()))
        findings = structural + bills
        # A rejected finding is a decision: never raise it again.
        rejected = {fp for fp, e in existing.items() if e["status"] == "rejected"}
        findings = [f for f in findings if f.fingerprint not in rejected]
        seen = {f.fingerprint for f in structural}

        counts = {}
        if dry_run:
            conn.rollback()
        else:
            counts = save_findings(conn, findings, seen)
            conn.commit()
        open_total = conn.execute(
            "SELECT kind, count(*) AS n FROM filing_audit_findings WHERE status = 'open' "
            "GROUP BY kind ORDER BY kind").fetchall()
        summary = {
            "open": {r["kind"]: r["n"] for r in open_total},
            "found": dict(Counter(f.kind for f in findings if f.status == "open")),
            "saved": counts,
            "candidates_waiting": max(len(candidates) - settings["max_screens"], 0),
            **dict(s_notes + b_notes),
        }
        for f in findings:
            if f.status == "open":
                logger.info("[audit] %s: %s", f.kind, f.summary)
        logger.info("[audit] %s", json.dumps(summary, default=str))
        return summary
    finally:
        if own:
            conn.close()


# ── Applying an approved finding ──────────────────────────────────────────────

class AuditActionError(Exception):
    """An approval that cannot be applied (stale finding, bad folder)."""


def _refile_rows(conn, moves, folder: str) -> list[dict]:
    """Point each row at `folder` so step 4 (re)files it there."""
    out = []
    for m in moves:
        r = conn.execute("SELECT id, status, filed_path FROM invoices WHERE id = ?",
                         (m["id"],)).fetchone()
        if not r:
            out.append({"id": m["id"], "outcome": "gone"})
            continue
        status, filed = r["status"], r["filed_path"]
        if status in ("filed", "unrouted") and filed:
            conn.execute(
                "UPDATE invoices SET status = 'approved', inbox_path = filed_path, "
                "filed_path = NULL, filed_at = NULL, vendor_folder = ?, "
                "vendor_match_score = 1.0 WHERE id = ?", (folder, m["id"]))
        elif status == "paid" and filed:
            conn.execute(
                "UPDATE invoices SET inbox_path = filed_path, filed_path = NULL, "
                "filed_at = NULL, vendor_folder = ?, vendor_match_score = 1.0 "
                "WHERE id = ?", (folder, m["id"]))
        elif status in ("approved", "paid"):
            conn.execute("UPDATE invoices SET vendor_folder = ?, vendor_match_score = 1.0 "
                         "WHERE id = ?", (folder, m["id"]))
        else:
            out.append({"id": m["id"], "outcome": f"skipped ({status})"})
            continue
        out.append({"id": m["id"], "outcome": "queued for filing"})
    return out


def apply_finding(conn, finding_id: int, decision: str, actor: str,
                  folder: str | None = None, note: str | None = None) -> dict:
    """Approve or reject one open finding. Does NOT commit.

    approve:
      refile          confirm the vendor's folder in the registry and point the
                      rows at it; step 4 (--closeout-only) moves the files
      confirm_folder  confirm the registry entry (optionally a corrected folder)
      manual          acknowledged; a person files the rows by hand
      restore         send the row back: 'fetched' (a PDF, re-parsed and then
                      approved as usual) or 'review' (not a PDF)
    reject: a proposed new-vendor folder is dropped from the registry.
    """
    r = conn.execute("SELECT * FROM filing_audit_findings WHERE id = ? FOR UPDATE",
                     (finding_id,)).fetchone()
    if not r:
        raise AuditActionError("finding not found")
    f = dict(r)
    if f["status"] != "open":
        raise AuditActionError(f"finding is {f['status']}, not open")
    proposal = f["proposal"] if isinstance(f["proposal"], dict) else json.loads(f["proposal"] or "{}")
    result: dict = {"id": finding_id, "kind": f["kind"]}

    if decision == "reject":
        if proposal.get("action") == "confirm_folder" and f.get("vendor_key"):
            forget(conn, f["vendor_key"])
        new_status = "rejected"
    elif decision == "approve":
        action = proposal.get("action")
        if action in ("refile", "confirm_folder"):
            target = proposal.get("folder")
            if folder and folder != target:
                parent, llcs = _entities()
                target, why = validate_folder_name(folder, [], parent, llcs)
                if not target:
                    raise AuditActionError(why)
            if not target:
                raise AuditActionError("finding has no folder")
            record(conn, proposal.get("vendor_name") or "", target, status="confirmed",
                   source="audit", decided_by=actor)
            result["folder"] = target
            if action == "refile":
                result["rows"] = _refile_rows(conn, proposal.get("moves") or [], target)
                result["needs_closeout"] = any(x["outcome"] == "queued for filing"
                                               for x in result["rows"])
        elif action == "manual":
            result["note"] = "acknowledged — nothing changed"
        elif action == "restore":
            to_status = proposal.get("to_status") or "fetched"
            if to_status not in ("fetched", "review"):
                raise AuditActionError(f"bad restore status {to_status!r}")
            cur = conn.execute(
                "UPDATE invoices SET status = ?, "
                "classification = CASE WHEN classification IN ('payment_notice', 'other', 'report') "
                "                      THEN 'invoice' ELSE classification END, "
                "intake_note = trim(COALESCE(intake_note, '') || ' ' || ?) "
                f"WHERE id = ? AND status IN {sql_in(SET_ASIDE_STATUSES)} RETURNING id",
                (to_status, f"Restored by the filing audit, approved by {actor}.",
                 f["invoice_ids"][0]))
            if not cur.fetchone():
                raise AuditActionError("the document is no longer dismissed or in review")
            result["to_status"] = to_status
        else:
            raise AuditActionError(f"unknown proposal action {action!r}")
        new_status = "approved"
    else:
        raise AuditActionError("decision must be approve or reject")

    conn.execute(
        "UPDATE filing_audit_findings SET status = ?, decided_by = ?, decided_at = NOW(), "
        "decision_note = ?, updated_at = NOW() WHERE id = ?",
        (new_status, actor, (note or "")[:500] or None, finding_id))
    result["status"] = new_status
    return result


def main():
    import argparse
    from _common import ap_config_path
    p = argparse.ArgumentParser(description="AP filing audit (step 5)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-model", action="store_true", help="code checks only")
    p.add_argument("--config", default=ap_config_path())
    a = p.parse_args()
    with open(a.config) as fh:
        config = json.load(fh)
    print(json.dumps(run_audit(config, dry_run=a.dry_run, ask_model=not a.no_model),
                     indent=2, default=str))


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    main()
