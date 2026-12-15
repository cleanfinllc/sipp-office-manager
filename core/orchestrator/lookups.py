"""Read-only lookups the orchestrator answers from — fixed SQL, not model SQL.

Each lookup returns plain data plus the list of SOURCES it consulted, so an
answer can say what was checked and what was not. "No row" is never reported
as "no": an invoice lookup that finds nothing says which sources were empty,
and lists near misses.

Nothing in this module writes (``tests/unit/test_orchestrator_write_ratchet.py``).
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any

import structlog

from core.portfolio import (
    identifying_terms,
    is_complement_scope,
    scope_allows,
    text_matcher,
)

from .entities import (
    VendorMatch,
    email_domain,
    internal_domains,
    near_miss_kind,
    normalize_invoice_number,
    resolve_site,
    resolve_vendor,
    vendor_candidates,
    vendor_key,
)

logger = structlog.get_logger(__name__)

# What each AP status means to someone asking "has it been processed?".
AP_STATUS_MEANING = {
    "fetched": "received, waiting to be parsed",
    "parsed": "parsed, waiting for approval",
    "pending_approval": "parsed, waiting for approval",
    "approved": "approved, not yet filed",
    "error": "parse failed — needs a retry",
    "review": "held for review (not treated as a payable)",
    "filed": "approved and filed to the vendor folder",
    "paid": "marked paid",
    "dismissed": "dismissed by a person",
    "deleted": "deleted by a person",
    "unrouted": "approved, waiting for a vendor-folder mapping",
}

_PAYMENT_WORDS = re.compile(
    r"\b(?:was paid|been paid|paid electronically|payment (?:was )?(?:submitted|sent|made|"
    r"processed)|proof of payment|payment proof|has been processed|processed today)\b", re.I)
_AMOUNT = re.compile(r"\$\s?([0-9][0-9,]*\.[0-9]{2})")


def _iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _days_since(value, now: datetime) -> int | None:
    if not value:
        return None
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, (now - dt).days)


def _amount(value) -> float | None:
    try:
        return None if value is None else round(float(value), 2)
    except (TypeError, ValueError):
        return None


# ── mail ───────────────────────────────────────────────────────────────────

def platform_subject(subject: str) -> bool:
    """True for mail the platform sent itself (reports quote vendor names and
    invoice numbers, and otherwise crowd the vendor's own mail out of search)."""
    from core.email_subject import internal_subject_prefix

    prefix = (internal_subject_prefix() or "").strip().lower()
    s = (subject or "").strip().lower()
    for lead in ("re:", "fwd:", "fw:"):
        while s.startswith(lead):
            s = s[len(lead):].strip()
    return bool(prefix) and s.startswith(prefix)


def withheld_matcher(scope):
    """Matcher for mail a scoped session must not be shown: text naming an
    entity its scope leaves out. None for a full-access session."""
    excluded = getattr(scope, "excluded", None)
    return text_matcher(identifying_terms(excluded)) if excluded else None


def mail_search(provider, query: str, *, days: int = 180, limit: int = 15,
                withhold=None) -> list[dict]:
    """Messages matching *query* in the last *days*, platform mail removed.

    *withhold*: a compiled matcher (:func:`withheld_matcher`); a message whose
    subject or correspondents it hits is left out.

    The query is a portable one (plain text, ``from:``, ``subject:``); the
    platform's own mail is filtered here rather than with a Gmail-only
    ``-subject:`` so the search works on either mail backend.
    """
    res = provider.fetch_messages(query=query, max_results=50,
                                  newer_than_days=days, folder_scope="anywhere")
    out = []
    for m in getattr(res, "messages", res) or []:
        if platform_subject(m.subject):
            continue
        if withhold is not None and withhold.search(
                " ".join([str(m.subject or ""), str(m.from_ or ""), *map(str, m.to or [])])):
            continue
        out.append({"message_id": m.message_id, "thread_id": m.thread_id,
                    "date": m.date, "from": m.from_, "to": list(m.to or []),
                    "subject": m.subject})
        if len(out) >= limit:
            break
    return out


def _payment_claim(provider, message_id: str) -> dict | None:
    """Our own reply saying an invoice was paid: the sentence and any amount.

    Quoted history is removed first, so a vendor's "if payment has already
    been processed, disregard" quoted under our reply is not read as ours.
    """
    from core.mail_text import strip_quoted_history

    try:
        msg = provider.get_message(message_id, include_body=True)
    except Exception as exc:  # noqa: BLE001 - one unreadable message is not fatal
        logger.warning("orchestrator: could not read message %s: %s", message_id, exc)
        return None
    text = strip_quoted_history(msg.body or "")
    hit = _PAYMENT_WORDS.search(text)
    if not hit:
        return None
    start = max(0, hit.start() - 120)
    return {"message_id": message_id, "date": msg.date,
            "excerpt": text[start:hit.end() + 160].strip(),
            "amounts": [float(a.replace(",", "")) for a in _AMOUNT.findall(text)]}


# ── invoice lifecycle ──────────────────────────────────────────────────────

_AP_COLUMNS = ("id, vendor_name, invoice_number, amount_due, invoice_date, due_date, "
               "status, email_received_at, email_sender, email_subject, gmail_thread_id, "
               "attachment_filename, filed_path, filed_at, paid_at, billed_to_llc, "
               "classification, description")


def invoice_lifecycle(*, vendor: str, invoice_number: str, ap_conn, om_conn,
                      mail_provider=None, mail_days: int = 180,
                      scope_names: set | None = None, now: datetime | None = None) -> dict:
    """Where an invoice is in its life: received, ingested, approved/filed,
    paid, costed — each stage with its evidence, or the reason it is unknown.

    *scope_names*: None for full access, else the LLC names (legal, short and
    invoice aliases) the caller may see. A scoped session gets no mailbox
    search — the mailbox is portfolio-wide (same rule as AE-Live).
    """
    now = now or datetime.now(timezone.utc)
    asked = normalize_invoice_number(invoice_number)
    sources: list[dict] = []

    candidates = vendor_candidates(om_conn, ap_conn)
    resolution = resolve_vendor(vendor, candidates) if vendor else None
    match: VendorMatch | None = resolution.unique if resolution else None
    keys = {match.key} if match else set()

    def vendor_ok(name) -> bool:
        return not keys or vendor_key(name) in keys

    def scoped(llc) -> bool:
        return scope_allows(scope_names, llc)

    # 1. ap.invoices — every row, every status (a dismissed or deleted row is
    #    still an answer: someone decided something about it).
    ap_rows = [dict(r) for r in ap_conn.execute(
        f"SELECT {_AP_COLUMNS} FROM invoices ORDER BY id").fetchall()]
    ap_rows = [r for r in ap_rows if scoped(r.get("billed_to_llc"))]
    exact, near, other_vendor = [], [], []
    for r in ap_rows:
        num = normalize_invoice_number(r.get("invoice_number"))
        if not num:
            continue
        if num == asked:
            (exact if vendor_ok(r.get("vendor_name")) else other_vendor).append(r)
        elif vendor_ok(r.get("vendor_name")):
            kind = near_miss_kind(asked, num)
            if kind:
                near.append({**r, "near_miss": kind})
    sources.append({"source": "ap.invoices", "checked": True,
                    "found": len(exact), "near_misses": len(near)})

    # 2. om.invoice_history — the O&M cost record (PDF scan and QBO).
    cost_rows = [dict(r) for r in om_conn.execute(
        "SELECT invoice_id, project_co, vendor_name, invoice_num, invoice_date, "
        "amount_usd, cost_type, source, status, pdf_path, qbo_txn_id "
        "FROM invoice_history ORDER BY invoice_id").fetchall()]
    cost_rows = [r for r in cost_rows if scoped(r.get("project_co"))]
    cost_exact = [r for r in cost_rows if vendor_ok(r.get("vendor_name"))
                  and normalize_invoice_number(r.get("invoice_num")) == asked]
    cost_near = []
    for r in cost_rows:
        if not vendor_ok(r.get("vendor_name")):
            continue
        kind = near_miss_kind(asked, r.get("invoice_num"))
        if kind:
            cost_near.append({**r, "near_miss": kind})
    qbo_rows = [r for r in cost_rows if r.get("source") == "qbo"
                and keys and vendor_key(r.get("vendor_name")) in keys]
    sources.append({"source": "om.invoice_history", "checked": True,
                    "found": len(cost_exact), "near_misses": len(cost_near),
                    "qbo_rows_for_vendor": len(qbo_rows)})

    # 3. the mailbox — did it arrive, and did WE say it was paid?
    mail: dict[str, Any] = {"checked": False, "reason": ""}
    if scope_names is not None and not is_complement_scope(scope_names):
        mail["reason"] = "not searched: the mailbox is portfolio-wide and this session is scoped"
    elif mail_provider is None:
        mail["reason"] = "not searched: no mail provider available"
    else:
        numbers = {invoice_number.strip()} | {str(r.get("invoice_number")) for r in exact + near}
        try:
            hits: dict[str, dict] = {}
            for num in sorted(n for n in numbers if n):
                for m in mail_search(mail_provider, f'"{num}"', days=mail_days,
                                     withhold=withheld_matcher(scope_names)):
                    m["matched"] = num
                    hits.setdefault(m["message_id"], m)
            ours = internal_domains()
            vendor_domains = match.domains if match else set()
            for m in hits.values():
                d = email_domain(m["from"])
                m["direction"] = ("vendor" if d in vendor_domains else
                                  "ours" if d in ours else "other")
            claims = []
            for m in sorted(hits.values(), key=lambda m: str(m.get("date") or "")):
                if m["direction"] == "ours" and len(claims) < 6:
                    claim = _payment_claim(mail_provider, m["message_id"])
                    if claim:
                        claim["subject"] = m["subject"]
                        claims.append(claim)
            mail = {"checked": True, "days": mail_days, "messages": list(hits.values()),
                    "payment_claims": claims, "searched_numbers": sorted(numbers)}
        except Exception as exc:  # noqa: BLE001 - "could not ask" is not "nothing there"
            logger.warning("orchestrator: mailbox search failed: %s", exc)
            mail = {"checked": False, "reason": f"mailbox search failed: {exc}"}
    sources.append({"source": "mailbox", "checked": mail.get("checked", False),
                    "found": len(mail.get("messages") or []),
                    "reason": mail.get("reason", "")})

    # 4. payment evidence, strongest first.
    # The invoice the payment evidence is about: the exact match, else a SINGLE
    # near miss (a typo'd number still has a payment to find).
    primary = exact[-1] if exact else (near[0] if len(near) == 1 else None)
    paid: dict[str, Any] = {"status": "unknown", "evidence": []}
    if primary and primary.get("status") == "paid":
        paid = {"status": "yes", "evidence": [
            {"kind": "ap_status", "ap_id": primary["id"], "paid_at": _iso(primary.get("paid_at"))}]}
    if primary and primary.get("amount_due") is not None:
        amt = _amount(primary.get("amount_due"))
        inv_date = _iso(primary.get("invoice_date"))
        # A QBO payment is one transaction split into per-LLC rows; compare its
        # total, and only payments on or after the invoice date.
        by_txn: dict[str, dict] = {}
        for q in qbo_rows:
            if (q.get("status") or "active") not in ("active", None):
                continue
            t = by_txn.setdefault(str(q.get("qbo_txn_id") or f"row{q['invoice_id']}"),
                                  {"rows": [], "total": 0.0, "date": _iso(q.get("invoice_date"))})
            t["rows"].append(q)
            t["total"] += _amount(q.get("amount_usd")) or 0.0
        for txn, t in sorted(by_txn.items(), key=lambda kv: str(kv[1]["date"])):
            if amt is not None and round(t["total"], 2) == amt and \
                    (inv_date is None or str(t["date"] or "") >= inv_date[:10]):
                # The vendor bills this exact amount on other invoices too: the
                # payment matches by amount and date, not by invoice number.
                twins = [r["id"] for r in ap_rows if r["id"] != primary["id"]
                         and vendor_ok(r.get("vendor_name"))
                         and _amount(r.get("amount_due")) == amt
                         and r.get("status") not in ("dismissed", "deleted")]
                paid["status"] = "likely" if twins else "yes"
                paid["evidence"].append({"kind": "qbo", "qbo_txn_id": txn,
                                         "same_amount_invoices": twins,
                                         "invoice_id": t["rows"][0]["invoice_id"],
                                         "date": t["date"], "amount": amt,
                                         "llcs": sorted({r.get("project_co") for r in t["rows"]})})
                break
    for claim in mail.get("payment_claims") or []:
        amt = _amount(primary.get("amount_due")) if primary else None
        if amt is None or not claim["amounts"] or amt in claim["amounts"]:
            if paid["status"] not in ("yes", "likely"):
                paid["status"] = "claimed"
            paid["evidence"].append({"kind": "our_email", **claim})
    # The QBO feed is only as current as its last ingest: a payment made after
    # the newest QBO row is "not ingested yet", never "not paid" (production's
    # feed stopped at 2025-05 while 2026 invoices were being asked about).
    qbo_dates = [_iso(r.get("invoice_date")) for r in cost_rows
                 if r.get("source") == "qbo" and r.get("invoice_date")]
    qbo_through = max(qbo_dates) if qbo_dates else None
    paid["qbo_feed_through"] = qbo_through
    ref = next((r for r in exact + near), None)
    ref_date = _iso((ref or {}).get("invoice_date")) if ref else None
    paid["qbo_feed_stale"] = bool(qbo_through is None
                                  or (ref_date is not None and qbo_through < ref_date))
    if not paid["evidence"]:
        if paid["qbo_feed_stale"]:
            paid["reason"] = ("the QBO payment feed has no rows at all"
                              if qbo_through is None else
                              f"the QBO payment feed only runs through "
                              f"{qbo_through[:10]}, before this invoice; a payment would not "
                              "be visible yet")
        else:
            paid["reason"] = ("no QBO payment row under this vendor's names" if keys
                              else "vendor not resolved, so QBO rows were not matched")
    elif paid["qbo_feed_stale"] and paid["status"] not in ("yes", "likely"):
        paid["reason"] = (f"QBO payment feed only runs through {(qbo_through or 'nothing')[:10]}, "
                          "so the bank payment could not be confirmed there")

    return {
        "asked": {"vendor": vendor, "invoice_number": invoice_number, "normalized": asked},
        "vendor": match.as_dict() if match else None,
        "vendor_ambiguous": [m.as_dict() for m in resolution.matches]
        if resolution and resolution.ambiguous else [],
        "ap": {"exact": exact, "near_misses": near, "same_number_other_vendor": other_vendor},
        "costs": {"exact": cost_exact, "near_misses": cost_near},
        "mail": mail,
        "paid": paid,
        "sources": sources,
        "as_of": now.isoformat(timespec="seconds"),
    }


def vendor_invoices(*, vendor: str, ap_conn, om_conn, scope_names: set | None = None,
                    limit: int = 10) -> dict:
    """A vendor's most recent AP invoices, newest first — the answer to "did we
    get X's invoice?" when no number was given. Same key-based vendor match
    and scope rule as :func:`invoice_lifecycle`."""
    resolution = resolve_vendor(vendor, vendor_candidates(om_conn, ap_conn)) if vendor else None
    match = resolution.unique if resolution else None
    if match is None:
        return {"vendor": None, "asked": vendor, "invoices": [],
                "vendor_ambiguous": [m.as_dict() for m in resolution.matches]
                if resolution and resolution.ambiguous else []}
    rows = [dict(r) for r in ap_conn.execute(
        f"SELECT {_AP_COLUMNS} FROM invoices ORDER BY id").fetchall()]
    rows = [r for r in rows if vendor_key(r.get("vendor_name")) == match.key
            and scope_allows(scope_names, r.get("billed_to_llc"))]
    rows.sort(key=lambda r: (str(r.get("email_received_at") or ""), r["id"]), reverse=True)
    return {"vendor": match.as_dict(), "asked": vendor, "invoices": rows[:limit],
            "total": len(rows), "vendor_ambiguous": []}


# ── O&M: site performance and tickets ─────────────────────────────────────

_FLAGGED = ("underperforming", "non-working")
OPEN_TICKET_SQL = (
    "SELECT incident_id, site_id, inverter_id, ae_site_name, ae_inverter_name, status, "
    "priority, origin, fault_type, detected_at, vendor_id, dispatch_email_sent_at, "
    "last_vendor_reply_at, vendor_confirmed, gmail_thread_id IS NOT NULL AS has_thread "
    "FROM incident_tracker WHERE status <> 'CLOSED'")


def _ticket_view(row: dict, now: datetime) -> dict:
    t = dict(row)
    last_contact = max((v for v in (t.get("dispatch_email_sent_at"),
                                    t.get("last_vendor_reply_at")) if v),
                       key=lambda v: str(v), default=None)
    t["days_since_vendor_contact"] = _days_since(last_contact, now)
    t["days_open"] = _days_since(t.get("detected_at"), now)
    for k in ("detected_at", "dispatch_email_sent_at", "last_vendor_reply_at"):
        t[k] = _iso(t.get(k))
    return t


def _om_threshold(name: str, default):
    try:
        from core.config_loader import module_config_path
        import json
        with open(module_config_path("om-manager", "om-config.json"), encoding="utf-8") as f:
            return (json.load(f).get("thresholds") or {}).get(name, default)
    except Exception:  # noqa: BLE001
        return default


def site_performance(*, site: str, om_conn, days: int = 7, min_days: int | None = None,
                     scope_llcs: set | None = None, now: datetime | None = None) -> dict:
    """CF performance of every inverter at a site over the last *days*, with
    the open tickets on each.

    An inverter is FLAGGED when its latest reading is non-working, or when it
    has been underperforming/non-working for *min_days* consecutive readings
    ending at the latest (default: om-config ``thresholds.confirmation_days``,
    the same window the nightly CF lifecycle uses).
    """
    now = now or datetime.now(timezone.utc)
    min_days = int(min_days or _om_threshold("confirmation_days", 3))
    resolved = resolve_site(om_conn, site)
    if resolved is None:
        return {"site": site, "resolved": None,
                "error": f"no unique site matches {site!r}", "inverters": [], "tickets": []}
    if not scope_allows(scope_llcs, resolved["project_co"]):
        return {"site": site, "resolved": None,
                "error": "that site is outside your portfolio scope",
                "inverters": [], "tickets": []}

    rows = om_conn.execute(
        "SELECT ir.inverter_id, ir.ae_site_name, ir.ae_inverter_name, c.report_date, "
        "c.cf_pct, c.status, c.site_avg_cf_pct "
        "FROM inverter_registry ir LEFT JOIN inverter_cf_daily c "
        "  ON c.inverter_id = ir.inverter_id AND c.report_date >= CURRENT_DATE - ? "
        "WHERE ir.site_id = ? ORDER BY ir.ae_inverter_name, c.report_date",
        (int(days), resolved["site_id"])).fetchall()
    per: dict[int, dict] = {}
    for r in rows:
        inv = per.setdefault(r["inverter_id"], {
            "inverter_id": r["inverter_id"], "ae_site_name": r["ae_site_name"],
            "ae_inverter_name": r["ae_inverter_name"], "readings": []})
        if r["report_date"] is not None:
            inv["readings"].append({"date": _iso(r["report_date"]), "cf_pct": r["cf_pct"],
                                    "status": r["status"],
                                    "site_avg_cf_pct": r["site_avg_cf_pct"]})

    tickets = [_ticket_view(dict(r), now) for r in om_conn.execute(
        OPEN_TICKET_SQL + " AND site_id = ? ORDER BY incident_id",
        (resolved["site_id"],)).fetchall()]
    by_inverter: dict[Any, list] = {}
    for t in tickets:
        by_inverter.setdefault(t.get("inverter_id"), []).append(t)

    latest_date = max((x["date"] for inv in per.values() for x in inv["readings"]), default=None)
    out = []
    for inv in per.values():
        rd = inv["readings"]
        streak = 0
        for x in reversed(rd):
            if (x["status"] or "").lower() in _FLAGGED:
                streak += 1
            else:
                break
        ratios = [x["cf_pct"] / x["site_avg_cf_pct"] for x in rd
                  if (x["status"] or "").lower() in _FLAGGED and x["cf_pct"] is not None
                  and x["site_avg_cf_pct"]]
        latest = rd[-1] if rd else None
        stale = latest is not None and latest_date is not None and latest["date"] != latest_date
        flagged = bool(latest) and not stale and (
            (latest["status"] or "").lower() == "non-working" or streak >= min_days)
        out.append({
            "inverter_id": inv["inverter_id"], "ae_site_name": inv["ae_site_name"],
            "ae_inverter_name": inv["ae_inverter_name"],
            "latest": latest, "flagged_streak_days": streak, "flagged": flagged,
            "no_recent_data": not rd or stale,
            "avg_pct_of_site": round(100 * sum(ratios) / len(ratios), 1) if ratios else None,
            "open_tickets": by_inverter.get(inv["inverter_id"], []),
        })
    site_level = [t for t in tickets if t.get("inverter_id") not in per]
    return {"site": site, "resolved": resolved, "days": int(days), "min_days": min_days,
            "latest_reading": latest_date, "inverters": out,
            "flagged": [i for i in out if i["flagged"]],
            "site_level_tickets": site_level, "tickets": tickets,
            "as_of": now.isoformat(timespec="seconds")}


def ticket_status(*, incident_id: int, om_conn, scope_llcs: set | None = None,
                  now: datetime | None = None) -> dict:
    """One ticket: state, vendor contact clock, and the case agent's latest view."""
    now = now or datetime.now(timezone.utc)
    row = om_conn.execute(
        OPEN_TICKET_SQL.replace("WHERE status <> 'CLOSED'", "WHERE incident_id = ?")
        .replace("FROM incident_tracker",
                 ", right(coalesce(notes, ''), 600) AS notes_tail FROM incident_tracker"),
        (int(incident_id),)).fetchone()
    if row is None:
        return {"incident_id": incident_id, "error": "no such ticket"}
    t = _ticket_view(dict(row), now)
    if scope_llcs is not None:
        site = om_conn.execute("SELECT project_co FROM site_registry WHERE site_id = ?",
                               (t.get("site_id"),)).fetchone()
        # a ticket with no site is the home portfolio's
        if not scope_allows(scope_llcs, site["project_co"] if site else None):
            return {"incident_id": incident_id, "error": "outside your portfolio scope"}
    vendor = om_conn.execute("SELECT company_name FROM vendor_contacts WHERE vendor_id = ?",
                             (t.get("vendor_id"),)).fetchone() if t.get("vendor_id") else None
    t["vendor"] = vendor["company_name"] if vendor else None
    try:
        props = om_conn.execute(
            "SELECT proposal_id, action, status, mode, created_at, left(rationale, 240) AS rationale "
            "FROM agent_proposals WHERE incident_id = ? ORDER BY created_at DESC LIMIT 5",
            (int(incident_id),)).fetchall()
        t["case_agent_proposals"] = [{**dict(p), "created_at": _iso(p["created_at"])}
                                     for p in props]
    except Exception:  # noqa: BLE001 - the agent tables are optional
        t["case_agent_proposals"] = []
    return t
