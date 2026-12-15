"""Narrow, parameterised, READ-ONLY tools for the case agent.

There is deliberately no raw-SQL tool: vendor mail is untrusted input, and a
``run_readonly_sql`` escape hatch would let a prompt injection read any table.
Every tool here is scoped to the run's incident/site and takes no SQL.
"""
from __future__ import annotations

from typing import Any, Callable

TOOL_SCHEMA = {
    "get_inverter_production": {"days": "integer (1-90)"},
    "get_thread_message": {"message_id": "string, must already be in the case"},
    "search_precedent": {"query": "string"},
    "get_vendor_sla": {},
}


def _days(value: Any, default: int = 30) -> int:
    """Clamp a model-supplied day count; a string or junk falls back, never raises."""
    try:
        return min(max(int(value), 1), 90)
    except (TypeError, ValueError):
        return default


def get_inverter_production(case, days: int = 30) -> dict:
    """CF series for THIS ticket's inverter, limited to the last ``days`` days.

    Reads only what the case already holds (the case file carries
    ``TELEMETRY_DAYS``). Asking for more than that is reported, not faked: the
    result says how many days it actually holds.
    """
    from datetime import datetime, timedelta

    from core.om_case.case_file import TELEMETRY_DAYS

    asked = _days(days)
    rows = [r.data for r in case.telemetry if "cf_pct" in r.data]
    end_text = (case.as_of or datetime.now().isoformat())[:10]
    cutoff = (datetime.fromisoformat(end_text) - timedelta(days=asked)).date().isoformat()
    kept = [r for r in rows if str(r.get("report_date") or "") >= cutoff]
    return {"requested_days": asked, "held_days": TELEMETRY_DAYS,
            "note": ("the case holds fewer days than requested"
                     if asked > TELEMETRY_DAYS else ""),
            "readings": kept}


def get_thread_message(case, message_id: str) -> dict:
    """The full body of one message ALREADY in the case — never a new fetch."""
    for r in case.thread:
        if r.data.get("message_id") == message_id:
            return r.data
    return {"error": f"message {message_id} is not in the case file"}


def search_precedent(case, query: str = "") -> dict:
    """Closed cases like the ``query``, never this ticket, never in a replay.

    A real search (the ``query`` used to be ignored and the case's own
    precedent list echoed back). Scoped to CLOSED in the WHERE clause. In a
    replay the index holds outcomes from after the decision point, so it
    refuses.
    """
    if case.as_of:
        return {"cases": [], "note": "precedent is not searchable in a replay"}
    text = str(query or "").strip()[:300]
    if not text:
        return {"cases": [], "note": "empty query"}
    try:
        from core.vector_store import get_vector_store
        hits = get_vector_store().hybrid_search(
            text, ["om_case"], k=5, filters={"status": "CLOSED"})
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    out = []
    for hit in hits:
        meta = hit.get("metadata") or {}
        if str(meta.get("incident_id")) == str(case.incident_id):
            continue
        out.append(str(hit.get("content", ""))[:600])
    return {"cases": out}


def get_vendor_sla(case) -> dict:
    return {"vendor": case.vendor.get("assigned") or None,
            "sla_targets": case.vendor.get("sla_targets") or []}


TOOLS: dict[str, Callable[..., dict]] = {
    "get_inverter_production": get_inverter_production,
    "get_thread_message": get_thread_message,
    "search_precedent": search_precedent,
    "get_vendor_sla": get_vendor_sla,
}


def run_tool(case, name: str, args: dict[str, Any] | None = None) -> dict:
    """Run one allow-listed tool. Unknown names are refused, not ignored."""
    fn = TOOLS.get(name)
    if fn is None:
        return {"error": f"unknown tool {name!r}; allowed: {sorted(TOOLS)}"}
    try:
        return fn(case, **(args or {}))
    except TypeError as exc:
        return {"error": f"bad arguments for {name}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
