"""The read-only tool registry the orchestrator's open-ended mode calls.

One table of named tools with typed arguments. The model asks for tools by
name; anything not in the table is refused and recorded. Every tool is a READ
and applies the caller's portfolio scope itself — the model never sees a row
the caller may not see.

The same lookups back the recipes (``recipes.py``) and the MCP server
(``mcp_servers/sipp_db_server.py``), so a question answered in chat, by a
recipe, or by an external MCP client goes through one code path.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

import structlog

from core.portfolio import is_complement_scope

from . import lookups

logger = structlog.get_logger(__name__)

MAX_RESULT_CHARS = 6000


@dataclass
class ToolContext:
    om_conn: Any
    ap_conn: Any
    mail_provider: Any = None
    scope_llcs: set | None = None
    scope_names: set | None = None
    mail_days: int = 180
    observed_inverters: set = field(default_factory=set)
    observed_incidents: set = field(default_factory=set)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: dict[str, str]
    fn: Callable[[ToolContext, dict], dict]


def _int(v, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _invoice_lifecycle(ctx: ToolContext, a: dict) -> dict:
    return lookups.invoice_lifecycle(
        vendor=str(a.get("vendor") or ""), invoice_number=str(a.get("invoice_number") or ""),
        ap_conn=ctx.ap_conn, om_conn=ctx.om_conn, mail_provider=ctx.mail_provider,
        mail_days=ctx.mail_days, scope_names=ctx.scope_names)


def _site_performance(ctx: ToolContext, a: dict) -> dict:
    perf = lookups.site_performance(site=str(a.get("site") or ""), om_conn=ctx.om_conn,
                                    days=_int(a.get("days"), 7), scope_llcs=ctx.scope_llcs)
    for inv in perf.get("flagged") or []:
        ctx.observed_inverters.add(inv["inverter_id"])
    for t in perf.get("tickets") or []:
        ctx.observed_incidents.add(t["incident_id"])
    # The per-day readings are what the recipe renders; the model needs the summary.
    for inv in perf.get("inverters") or []:
        inv.pop("readings", None)
    return perf


def _ticket_status(ctx: ToolContext, a: dict) -> dict:
    t = lookups.ticket_status(incident_id=_int(a.get("incident_id"), 0), om_conn=ctx.om_conn,
                              scope_llcs=ctx.scope_llcs)
    if not t.get("error"):
        ctx.observed_incidents.add(t["incident_id"])
    return t


def _mail_search(ctx: ToolContext, a: dict) -> dict:
    # The mailbox is the HOME portfolio's channel: a session that holds the
    # home portfolio searches it (minus mail naming an entity it may not see);
    # any other scoped session does not.
    if ctx.scope_llcs is not None and not is_complement_scope(ctx.scope_llcs):
        return {"error": "mailbox search is not available in a portfolio-scoped session"}
    if ctx.mail_provider is None:
        return {"error": "no mail provider available"}
    days = min(_int(a.get("days"), ctx.mail_days), 730)
    return {"messages": lookups.mail_search(ctx.mail_provider, str(a.get("query") or ""),
                                            days=days,
                                            withhold=lookups.withheld_matcher(ctx.scope_llcs))}


def _sql_query(ctx: ToolContext, a: dict) -> dict:
    from core.data_analyst import DataAnalyst
    from core.llm_client import LLMClient

    res = DataAnalyst(LLMClient()).answer(str(a.get("question") or ""),
                                          allowed_llcs=ctx.scope_llcs)
    rows = [list(r) for r in (res.get("rows") or [])[:30]]
    return {"sql": res.get("sql"), "columns": res.get("columns"), "rows": rows,
            "row_count": len(res.get("rows") or []), "answer": res.get("answer")}


def _ae_live(ctx: ToolContext, a: dict) -> dict:
    from core.ae_analyst import AEAnalyst

    res = AEAnalyst().answer_sync(str(a.get("question") or ""), max_steps=10,
                                  allowed_llcs=ctx.scope_llcs)
    return {"answer": res.get("answer"), "error": res.get("error"),
            "tools_used": [t.get("tool") for t in res.get("tool_trace") or []
                           if isinstance(t, dict)]}


TOOLS: dict[str, Tool] = {t.name: t for t in (
    Tool("invoice_lifecycle",
         "Where a vendor invoice stands: AP intake/approval/filing, O&M cost record, "
         "payment evidence, and the mailbox. Reports near-miss numbers (typos).",
         {"vendor": "vendor name as the user wrote it", "invoice_number": "invoice number"},
         _invoice_lifecycle),
    Tool("site_performance",
         "Every inverter at one site: capacity-factor (CF) readings over N days, which are "
         "flagged (non-working / underperforming streak) and the open tickets on each.",
         {"site": "site / LLC / project name", "days": "look-back days (default 7)"},
         _site_performance),
    Tool("ticket_status",
         "One O&M ticket: status, vendor, dispatch and last-reply dates, days silent, and "
         "the case agent's latest proposals.",
         {"incident_id": "ticket number"}, _ticket_status),
    Tool("mail_search",
         "Search the mailbox (platform report mail excluded). Plain text, from:, subject:.",
         {"query": "search text", "days": "look-back days (default 180)"}, _mail_search),
    Tool("sql_query",
         "Answer a data question with read-only SQL over the platform databases (AR, AP, "
         "O&M, finance). Use for totals, lists and history the other tools do not cover.",
         {"question": "the data question in plain English"}, _sql_query),
    Tool("ae_live",
         "Ask the live AlsoEnergy monitoring agent (current output, today's alerts, "
         "live inverter state).",
         {"question": "the live-monitoring question"}, _ae_live),
)}


def schema() -> list[dict]:
    return [{"name": t.name, "description": t.description, "args": t.params}
            for t in TOOLS.values()]


def run_tool(ctx: ToolContext, name: str, args: dict | None) -> dict:
    tool = TOOLS.get(name)
    if tool is None:
        return {"error": f"unknown tool {name!r}; allowed: {sorted(TOOLS)}"}
    try:
        return tool.fn(ctx, dict(args or {}))
    except Exception as exc:  # noqa: BLE001 - a failing tool is reported to the model
        logger.warning("orchestrator tool %s failed: %s", name, exc)
        return {"error": f"{name} failed: {type(exc).__name__}: {exc}"}


def compact(result: Any) -> str:
    text = json.dumps(result, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + f'… (truncated, {len(text)} chars)'
    return text
