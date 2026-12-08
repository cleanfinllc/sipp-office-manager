"""Recipes — deterministic plans for the requests people make most.

The model's only job for a recipe is to fill its parameters (vendor, invoice
number, site, ticket ids). The lookups, the decision of what to propose and the
wording of the answer are code, so the answer to "has invoice X been
processed?" does not depend on how a model phrased a SQL query that day.

Each recipe returns a :class:`RecipeResult`: markdown, the sources consulted,
the proposals (still to be gated by ``policy.evaluate``) and what it OBSERVED
(the inverters and tickets the policy will allow actions on).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import lookups
from .actions import ProposedAction
from .entities import normalize_invoice_number

STALLED_STATUSES = ("DISPATCHED", "PARTS_PENDING", "VENDOR_CONFIRMED")


@dataclass
class RecipeResult:
    answer: str
    sources: list = field(default_factory=list)
    proposals: list[ProposedAction] = field(default_factory=list)
    observed_inverters: set = field(default_factory=set)
    observed_incidents: set = field(default_factory=set)
    data: dict = field(default_factory=dict)


def _money(v) -> str:
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return "amount unknown"


def _d(v) -> str:
    return str(v)[:10] if v else "?"


def _sources_line(sources: list) -> str:
    parts = []
    for s in sources:
        if s.get("checked"):
            parts.append(f"{s['source']} ✓")
        else:
            parts.append(f"{s['source']} ✗ ({s.get('reason') or 'not checked'})")
    return "Sources: " + ", ".join(parts)


# ── invoice status ─────────────────────────────────────────────────────────

def _ap_line(r: dict) -> str:
    meaning = lookups.AP_STATUS_MEANING.get(r.get("status"), r.get("status"))
    bits = [f"AP #{r['id']}: **{r.get('invoice_number')}** {_money(r.get('amount_due'))}",
            f"invoice date {_d(r.get('invoice_date'))}"]
    if r.get("due_date"):
        bits.append(f"due {_d(r.get('due_date'))}")
    bits.append(f"status **{r.get('status')}** — {meaning}")
    if r.get("filed_at") and r.get("status") in ("filed", "paid"):
        bits.append(f"filed {_d(r.get('filed_at'))}")
    if r.get("paid_at"):
        bits.append(f"paid {_d(r.get('paid_at'))}")
    if r.get("email_received_at"):
        bits.append(f"arrived {_d(r.get('email_received_at'))} "
                    f"(\"{(r.get('email_subject') or '')[:70]}\")")
    return "; ".join(bits)


def render_invoice(res: dict) -> str:
    asked = res["asked"]
    vendor = (res.get("vendor") or {}).get("canonical") or asked.get("vendor") or "?"
    lines = [f"**Invoice {asked['invoice_number']} — {vendor}**", ""]
    if res.get("vendor_ambiguous"):
        names = ", ".join(v["canonical"] for v in res["vendor_ambiguous"])
        lines += [f"⚠ \"{asked['vendor']}\" matches several vendors ({names}); "
                  "results below are not narrowed to one.", ""]
    elif asked.get("vendor") and not res.get("vendor"):
        lines += [f"⚠ No vendor on record matches \"{asked['vendor']}\"; searched by "
                  "number across all vendors.", ""]

    ap, costs, mail, paid = res["ap"], res["costs"], res["mail"], res["paid"]
    found = ap["exact"]
    near = ap["near_misses"]
    if found:
        lines.append("Found in AP:")
        lines += [f"- {_ap_line(r)}" for r in found]
    else:
        lines.append(f"**No invoice numbered {asked['invoice_number']}** in AP.")
        if near:
            for r in near:
                lines.append(f"- **Did you mean {r.get('invoice_number')}?** ({r['near_miss']}) "
                             f"— {_ap_line(r)}")
    if ap.get("same_number_other_vendor"):
        lines.append("- Same number under a different vendor: " + "; ".join(
            f"AP #{r['id']} {r.get('vendor_name')} ({r.get('status')})"
            for r in ap["same_number_other_vendor"]))

    cost_rows = costs["exact"] or costs["near_misses"]
    if cost_rows:
        lines += ["", "O&M cost record:"]
        ap_by_num = {normalize_invoice_number(r.get("invoice_number")): r
                     for r in found + near}
        for c in cost_rows:
            line = (f"- {c.get('project_co')}: {c.get('invoice_num')} {_money(c.get('amount_usd'))}, "
                    f"{c.get('cost_type')}, dated {_d(c.get('invoice_date'))} "
                    f"(source {c.get('source')})")
            twin = ap_by_num.get(normalize_invoice_number(c.get("invoice_num")))
            if twin and twin.get("invoice_date") and c.get("invoice_date") \
                    and _d(twin["invoice_date"]) != _d(c["invoice_date"]):
                line += (f" ⚠ date differs from AP's {_d(twin['invoice_date'])} — the two "
                         "records parsed the PDF differently")
            lines.append(line)
    elif found or near:
        lines += ["", "Not in the O&M cost record yet."]

    lines += ["", "Payment:"]
    if paid["status"] in ("yes", "likely"):
        head = "**Paid**" if paid["status"] == "yes" else "**Probably paid**"
        lines.append(f"- {head} — " + "; ".join(_evidence(e) for e in paid["evidence"]))
        twins = [i for e in paid["evidence"] for i in e.get("same_amount_invoices") or []]
        if twins:
            lines.append("- ⚠ Matched by amount and date only: this vendor bills the same "
                         "amount on " + ", ".join(f"AP #{i}" for i in twins)
                         + ", so confirm the payment memo.")
        target = (found or near or [None])[0]
        if target and target.get("status") != "paid":
            lines.append(f"- ⚠ AP still shows AP #{target['id']} as **{target.get('status')}**, "
                         "not paid.")
    elif paid["status"] == "claimed":
        lines.append("- **Paid per our own email** — " + "; ".join(
            _evidence(e) for e in paid["evidence"]))
        target = (found or near or [None])[0]
        if target and target.get("status") != "paid":
            lines.append(f"- ⚠ AP still shows AP #{target['id']} as **{target.get('status')}**, "
                         "not paid.")
        if paid.get("qbo_feed_stale"):
            lines.append(f"- ⚠ Not confirmable in QBO: {paid.get('reason')}.")
    elif paid.get("qbo_feed_stale"):
        lines.append(f"- **Payment status unknown** — {paid.get('reason')}.")
    else:
        lines.append(f"- No payment evidence found ({paid.get('reason', 'unknown')}).")

    if mail.get("checked"):
        msgs = sorted(mail.get("messages") or [], key=lambda m: str(m.get("date") or ""))
        lines += ["", f"Mailbox (last {mail['days']} days, searched "
                      f"{', '.join(mail['searched_numbers'])}): {len(msgs)} message(s)"
                      + (":" if msgs else ".")]
        for m in msgs[-6:]:
            lines.append(f"- {_d_mail(m.get('date'))} · {m['direction']} · "
                         f"{(m.get('from') or '')[:40]} · \"{(m.get('subject') or '')[:70]}\"")
        if not found and not near and not msgs:
            lines.append(f"Nothing numbered {asked['invoice_number']} has arrived in the "
                         "mailbox in that window — most likely it has not been received.")
    lines += ["", _sources_line(res["sources"])]
    return "\n".join(lines)


def _d_mail(value) -> str:
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(str(value)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return str(value or "?")[:16]


def _evidence(e: dict) -> str:
    if e["kind"] == "ap_status":
        return f"AP #{e['ap_id']} marked paid {_d(e.get('paid_at'))}"
    if e["kind"] == "qbo":
        return (f"QBO payment {_money(e.get('amount'))} on {_d(e.get('date'))}"
                + (f" (txn {e['qbo_txn_id']})" if e.get("qbo_txn_id") else "")
                + (f" to {', '.join(x for x in e['llcs'] if x)}" if e.get("llcs") else ""))
    if e["kind"] == "our_email":
        amt = ", ".join(_money(a) for a in e.get("amounts") or [])
        return (f"our email of {_d_mail(e.get('date'))} (\"{e.get('subject', '')[:60]}\")"
                + (f" states {amt}" if amt else "")
                + f": “{' '.join(e.get('excerpt', '').split())[:220]}”")
    return str(e)


def invoice_status(params: dict, *, ap_conn, om_conn, mail_provider, scope_names,
                   mail_days: int) -> RecipeResult:
    if not params.get("invoice_number"):
        if not params.get("vendor"):
            return RecipeResult("Which invoice (vendor and number) should I look up?")
        res = lookups.vendor_invoices(vendor=str(params["vendor"]), ap_conn=ap_conn,
                                      om_conn=om_conn, scope_names=scope_names)
        return RecipeResult(render_vendor_invoices(res),
                            [{"source": "ap.invoices", "checked": True}], data=res)
    res = lookups.invoice_lifecycle(
        vendor=params.get("vendor") or "", invoice_number=str(params["invoice_number"]),
        ap_conn=ap_conn, om_conn=om_conn, mail_provider=mail_provider,
        mail_days=mail_days, scope_names=scope_names)
    return RecipeResult(render_invoice(res), res["sources"], data=res)


def render_vendor_invoices(res: dict) -> str:
    if res.get("vendor") is None:
        if res.get("vendor_ambiguous"):
            names = ", ".join(m["canonical"] for m in res["vendor_ambiguous"])
            return f"**{res['asked']}** could be several vendors: {names}. Which one?"
        return (f"No vendor matching **{res['asked']}** in AP, the O&M cost records or the "
                "vendor directory. Which invoice number should I look up?")
    v = res["vendor"]["canonical"]
    if not res["invoices"]:
        return f"**{v}**: no invoices in AP. Give me an invoice number to search the mailbox."
    lines = [f"**{v}** — {min(len(res['invoices']), res['total'])} most recent of "
             f"{res['total']} AP invoice(s), newest first:", "",
             "| AP # | Invoice | Amount | Invoice date | Arrived | Status | Billed to |",
             "|---|---|---|---|---|---|---|"]
    for r in res["invoices"]:
        lines.append(f"| {r['id']} | {r.get('invoice_number') or '—'} | "
                     f"{_money(r.get('amount_due'))} | {_d(r.get('invoice_date'))} | "
                     f"{_d(r.get('email_received_at'))} | "
                     f"{lookups.AP_STATUS_MEANING.get(r.get('status'), r.get('status'))} | "
                     f"{r.get('billed_to_llc') or '—'} |")
    lines += ["", "Ask about one by number for its full history (cost record, payment, mail)."]
    return "\n".join(lines)


# ── site performance -> ticket workflow ────────────────────────────────────

def plan_ticket_workflow(perf: dict, *, stall_days: int) -> list[ProposedAction]:
    """What to do for each flagged inverter, from current state only.

    * no open ticket          -> create one and dispatch it;
    * open, not yet dispatched -> dispatch it;
    * dispatched and silent for *stall_days* -> ask the case agent to review
      it (it proposes the vendor follow-up / escalation under its own policy);
    * otherwise it is in progress and nothing is proposed.
    """
    from .policy import DISPATCHABLE

    out: list[ProposedAction] = []
    to_dispatch: list[int] = []
    for inv in perf.get("flagged") or []:
        name = inv["ae_inverter_name"]
        tickets = inv.get("open_tickets") or []
        if not tickets:
            out.append(ProposedAction(
                "create_ticket",
                {"inverter_id": inv["inverter_id"], "then_dispatch": True,
                 "reason": f"{name}: {inv['flagged_streak_days']} day(s) flagged by CF"},
                rationale="flagged inverter with no open ticket",
                label=f"Open + dispatch a ticket for {name}"))
            continue
        for t in tickets:
            silent = t.get("days_since_vendor_contact")
            if silent is None:
                silent = t.get("days_open")
            if t["status"] in DISPATCHABLE:
                to_dispatch.append(t["incident_id"])
            elif t["status"] in STALLED_STATUSES and (silent or 0) >= stall_days:
                out.append(ProposedAction(
                    "run_case_agent", {"incident_id": t["incident_id"],
                                       "reason": f"{t['status']}, no vendor contact for {silent} days"},
                    rationale=f"ticket stalled {silent} days while the inverter is still flagged",
                    label=f"Case agent: chase ticket #{t['incident_id']} ({name}, "
                          f"silent {silent}d)"))
    if to_dispatch:
        ids = sorted(set(to_dispatch))
        out.append(ProposedAction(
            "dispatch_incidents", {"incident_ids": ids},
            rationale="open tickets on flagged inverters not yet dispatched",
            label="Dispatch ticket(s) " + ", ".join(f"#{i}" for i in ids)))
    return out


def render_site(perf: dict, *, stall_days: int) -> str:
    if perf.get("error"):
        return f"I couldn't resolve the site: {perf['error']}."
    r = perf["resolved"]
    lines = [f"**{r['project_co']}** — inverter CF over the last {perf['days']} days "
             f"(latest reading {perf.get('latest_reading') or 'none'}; flagged = "
             f"non-working, or underperforming {perf['min_days']}+ consecutive days)", ""]
    flagged = perf.get("flagged") or []
    total = len(perf.get("inverters") or [])
    if not flagged:
        lines.append(f"No inverter is flagged ({total} checked).")
    else:
        lines.append(f"**{len(flagged)} of {total} inverters flagged:**")
        lines.append("")
        lines.append("| Inverter | Latest CF | Site avg | % of site (flagged days) | Streak | Open ticket |")
        lines.append("|---|---|---|---|---|---|")
        for inv in flagged:
            lt = inv.get("latest") or {}
            tk = "; ".join(
                f"#{t['incident_id']} {t['status']}"
                + (f", vendor silent {t['days_since_vendor_contact']}d"
                   if t.get("days_since_vendor_contact") is not None else "")
                for t in inv.get("open_tickets") or []) or "none"
            cf = lt.get("cf_pct")
            avg = lt.get("site_avg_cf_pct")
            lines.append(
                f"| {inv['ae_inverter_name']} | {cf:.2f}% ({lt.get('status')}) | "
                f"{avg if avg is not None else '?'}% | {inv.get('avg_pct_of_site') or '?'}% | "
                f"{inv['flagged_streak_days']}d | {tk} |" if cf is not None else
                f"| {inv['ae_inverter_name']} | ? | ? | ? | {inv['flagged_streak_days']}d | {tk} |")
    dark = [i["ae_inverter_name"] for i in perf.get("inverters") or [] if i.get("no_recent_data")]
    if dark:
        lines += ["", f"⚠ No current CF reading for: {', '.join(dark[:8])}"
                      + (" …" if len(dark) > 8 else "")]
    if perf.get("site_level_tickets"):
        lines += ["", "Other open tickets at the site (not inverter CF): " + "; ".join(
            f"#{t['incident_id']} {t['ae_inverter_name']} {t['status']}"
            for t in perf["site_level_tickets"])]
    return "\n".join(lines)


def site_performance(params: dict, *, om_conn, scope_llcs, stall_days: int) -> RecipeResult:
    if not params.get("site"):
        return RecipeResult("Which site should I check?")
    perf = lookups.site_performance(site=params["site"], om_conn=om_conn,
                                    days=int(params.get("days") or 7),
                                    scope_llcs=scope_llcs)
    answer = render_site(perf, stall_days=stall_days)
    proposals = plan_ticket_workflow(perf, stall_days=stall_days) \
        if params.get("wants_action") else []
    observed_inv = {i["inverter_id"] for i in perf.get("flagged") or []}
    observed_inc = {t["incident_id"] for i in perf.get("flagged") or []
                    for t in i.get("open_tickets") or []}
    if params.get("wants_action"):
        answer += "\n\n" + (_workflow_summary(proposals) if proposals else
                            "Nothing to do: every flagged inverter's ticket is in progress.")
    sources = [{"source": "om.inverter_cf_daily", "checked": perf.get("resolved") is not None},
               {"source": "om.incident_tracker", "checked": perf.get("resolved") is not None}]
    return RecipeResult(answer, sources, proposals, observed_inv, observed_inc, data=perf)


def _workflow_summary(proposals: list[ProposedAction]) -> str:
    return "**Proposed ticket workflow** (nothing happens until you approve):\n" + "\n".join(
        f"- {p.label} — {p.rationale}" for p in proposals)


# ── ticket status ──────────────────────────────────────────────────────────

def ticket_status(params: dict, *, om_conn, scope_llcs, stall_days: int) -> RecipeResult:
    ids = params.get("incident_ids") or []
    if not ids:
        return RecipeResult("Which ticket number?")
    from .policy import DISPATCHABLE

    lines, proposals, observed = [], [], set()
    for iid in ids[:10]:
        t = lookups.ticket_status(incident_id=int(iid), om_conn=om_conn, scope_llcs=scope_llcs)
        if t.get("error"):
            lines.append(f"- #{iid}: {t['error']}")
            continue
        observed.add(t["incident_id"])
        silent = t.get("days_since_vendor_contact")
        lines.append(
            f"- **#{t['incident_id']}** {t.get('ae_site_name')} · {t.get('ae_inverter_name')} — "
            f"**{t['status']}** ({t.get('priority')}), open {t.get('days_open')}d, "
            f"vendor {t.get('vendor') or 'unassigned'}"
            + (f", dispatched {_d(t.get('dispatch_email_sent_at'))}" if t.get("dispatch_email_sent_at") else "")
            + (f", last vendor reply {_d(t.get('last_vendor_reply_at'))}" if t.get("last_vendor_reply_at") else "")
            + (f" — **silent {silent} days**" if silent is not None and silent >= stall_days else ""))
        for p in (t.get("case_agent_proposals") or [])[:2]:
            lines.append(f"  - case agent: {p['action']} ({p['status']}) — {p.get('rationale') or ''}")
        if params.get("wants_action"):
            if t["status"] in DISPATCHABLE:
                proposals.append(ProposedAction("dispatch_incidents",
                                                {"incident_ids": [t["incident_id"]]},
                                                label=f"Dispatch ticket #{t['incident_id']}"))
            elif t["status"] != "CLOSED":
                proposals.append(ProposedAction(
                    "run_case_agent", {"incident_id": t["incident_id"]},
                    label=f"Case agent: review ticket #{t['incident_id']} now"))
    return RecipeResult("\n".join(lines), [{"source": "om.incident_tracker", "checked": True}],
                        proposals, set(), observed)


def run_agent(params: dict, agents: dict[str, Any]) -> RecipeResult:
    key = params.get("agent")
    if not key:
        return RecipeResult("Which agent should run?")
    flags = params.get("flags") if isinstance(params.get("flags"), dict) else {}
    name = (agents.get(key) or {}).get("name", key)
    p = ProposedAction("run_agent", {"agent": key, "flags": flags},
                       label=f"Run {name}" + (f" with {flags}" if flags else ""))
    return RecipeResult(f"Ready to run **{name}**" + (f" with `{flags}`" if flags else "") + ".",
                        [], [p])
