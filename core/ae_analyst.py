"""
AlsoEnergy Live Analyst — Gemini + LangGraph ReAct agent with PowerTrack MCP tools.

Used by the orchestrator's third chat path (alongside action-routing and
DuckDB analyst). Answers questions that need *live* AE data — site alerts,
inverter performance, current output — by letting Gemini run a tool-using
loop against the PowerTrack MCP server that AlsoEnergy publishes.

Mixes MCP-supplied tools with one local DuckDB-backed tool that exposes
the om.incident_tracker table so the agent can correlate live state with
our own historical incident records (e.g. "the inverter that was faulty
yesterday").

Entry point: ``AEAnalyst().answer(question)``  (async)
"""

from __future__ import annotations

import asyncio
import json
import structlog
import os
from pathlib import Path
from typing import Any, Optional

from core.prompts import RenderedPrompt, render

logger = structlog.get_logger(__name__)

# A6: no sys.path shim — the repo root is on sys.path when this module is
# imported (pytest conftest, office_manager.py launcher, and every module
# script's own bootstrap). If this module is ever imported from a bare
# interpreter without the root on sys.path, add packaging metadata
# (pyproject [build-system]/[project]) rather than reintroducing the shim.
_ROOT = Path(__file__).resolve().parents[1]

# Eagerly load .env so GEMINI_API_KEY etc. are available when the AEAnalyst
# is constructed (the analyst doesn't import db.connection at module load).
try:
    from dotenv import load_dotenv
    load_dotenv(_ROOT / ".env")
except Exception:
    pass

# ── Config loading ────────────────────────────────────────────────────────────

def _load_llm_config() -> dict:
    from core.config_loader import config_path
    with open(config_path("llm.json"), encoding="utf-8") as f:
        return json.load(f)

def _resolve_mcp_server_config(server_block: dict, server_key: str = "powertrack") -> Optional[dict]:
    """Resolve a server config block from config/llm.json into the dict shape
    expected by MultiServerMCPClient.

    Returns None if no URL is configured (caller should error out).

    If `auth_mode` is "oauth" (default for streamable_http), attaches an OAuth
    provider (browser flow + file-backed token storage). If `auth_header` +
    `auth_value_env` are present and the env var is set, attaches that as a
    static Bearer header instead (legacy / shared-token MCP servers).
    """
    url = server_block.get("url") or os.environ.get(server_block.get("url_env", ""), "")
    if not url:
        return None

    cfg: dict[str, Any] = {
        "url": url,
        "transport": server_block.get("transport", "streamable_http"),
    }

    # Static bearer-token mode — auto-refresh if expired
    auth_header = server_block.get("auth_header")
    auth_value_env = server_block.get("auth_value_env")
    if auth_header and auth_value_env:
        try:
            from core.mcp_token_manager import get_valid_pt_token
            static_token = get_valid_pt_token(server_key, url, auth_value_env)
        except Exception as _exc:
            logger.warning("Token manager error for %s: %s", server_key, _exc)
            static_token = os.environ.get(auth_value_env, "")
        if static_token:
            prefix = server_block.get("auth_value_prefix", "")
            cfg["headers"] = {auth_header: f"{prefix}{static_token}"}
            return cfg

    # Otherwise: OAuth 2.1 flow with persisted tokens (default for MCP servers)
    auth_mode = server_block.get("auth_mode", "oauth")
    if auth_mode == "oauth":
        try:
            from core.mcp_oauth import build_oauth_provider
            cfg["auth"] = build_oauth_provider(server_url=url, server_key=server_key)
        except Exception as e:
            logger.warning("Could not build OAuth provider for %s: %s", server_key, e)

    return cfg

def summarize_ae_production(inverters: list[dict], daily_results: dict) -> dict:
    """Aggregate per-inverter daily kWh into the query_ae_production result.

    Pure so the None contract is unit-testable: a None day is UNKNOWN, never
    zero production. Averages are over KNOWN days only; an inverter with no
    known days reports avg_kwh=None and is NEVER flagged underperforming —
    that claim needs a measurement (underperforming=None, not False).

    Args:
        inverters: [{hardwareId, name, ratedKw}, ...]
        daily_results: {hardwareId: [kwh|None, ...]}
    """
    rows = []
    for inv in inverters:
        daily = daily_results[inv["hardwareId"]]
        known = [v for v in daily if v is not None]
        avg_kwh = sum(known) / len(known) if known else None
        rated = inv["ratedKw"]
        avg_cf = (avg_kwh / (rated * 24) * 100) \
            if (rated and avg_kwh is not None) else None
        rows.append({
            "name": inv["name"],
            "hardwareId": inv["hardwareId"],
            "daily_kwh": [round(v, 1) if v is not None else None
                          for v in daily],
            "days_unknown": len(daily) - len(known),
            "avg_kwh": round(avg_kwh, 1) if avg_kwh is not None else None,
            "rated_kw": rated,
            "avg_cf_pct": round(avg_cf, 1) if avg_cf is not None else None,
        })

    # Sort by avg_kwh descending, unknowns last.
    rows.sort(key=lambda r: (r["avg_kwh"] is None, -(r["avg_kwh"] or 0)))
    producing = [r for r in rows
                 if r["avg_kwh"] is not None and r["avg_kwh"] > 0]
    fleet_avg = sum(r["avg_kwh"] for r in producing) / len(producing) if producing else 0
    for r in rows:
        if r["avg_kwh"] is None:
            r["pct_of_fleet"] = None
            r["underperforming"] = None  # unknown, not "fine"
        else:
            r["pct_of_fleet"] = round(r["avg_kwh"] / fleet_avg * 100, 1) if fleet_avg else 0
            r["underperforming"] = r["pct_of_fleet"] < 80  # >20% below fleet avg

    return {
        "fleet_avg_kwh": round(fleet_avg, 1),
        "inverter_count": len(rows),
        "inverters": rows,
        "underperformers": [r["name"] for r in rows if r["underperforming"]],
    }


# ── Local incident_tracker tool ───────────────────────────────────────────────

def _powertrack_open_to(scope) -> bool:
    """May a scoped session use the live PowerTrack account?

    The account spans every AlsoEnergy site, so a portfolio-scoped session
    does not get it. A session with EVERYTHING EXCEPT some entities does when
    none of the left-out entities is on that account: there is then nothing
    in it the session may not see."""
    from core.portfolio import is_alsoenergy_entity, is_complement_scope
    return (is_complement_scope(scope)
            and not any(is_alsoenergy_entity(e) for e in scope.excluded))


def _build_local_tools(allowed_llcs: set | None = None):
    """Local LangChain tools that surface SIPP's own data alongside MCP tools.

    Phase 8: when *allowed_llcs* is given, every tool is hard-scoped to those
    LLCs at the SQL/row level, and the live-AE production tool is omitted
    (it reaches the whole AlsoEnergy account).

    Returns a list of LangChain Tool objects.
    """
    from langchain_core.tools import tool

    @tool
    def query_om_incident_tracker(
        site_name_like: str = "",
        days_back: int = 90,
        status: str = "",
        status_not: str = "",
        priority: str = "",
        limit: int = 25,
        ticket_ref: str = "",
    ) -> str:
        """Search the local SIPP database for historical inverter incidents.

        Use this whenever the user asks about PAST faults, dispatches, or any
        incident before today. Live AE state lives in the PowerTrack MCP tools;
        anything older comes from here.

        Args:
            site_name_like: substring to ILIKE-match against the site name
                (e.g. "Entity 1", "Entity 2"). Empty string = all sites.
            days_back: only return incidents detected within this many days
                from now. Default 90 (covers ~3 months). Set to 365 for a
                full year. Set to 1 for "yesterday".
            status: filter by status — one of MONITORING, DISPATCHED,
                PARTS_PENDING, VENDOR_CONFIRMED, PENDING_CLOSEOUT, CLOSED.
                Empty = all statuses.
            status_not: exclude rows with this status (e.g. "CLOSED" to
                return only open tickets). Empty = no exclusion.
            priority: HIGH_PRIORITY or BATCH. Empty = both.
            limit: max rows to return (default 25, cap 100).
            ticket_ref: look up a specific dispatch by ticket reference.
                Accepts "TKT-00042" (human-readable), a full UUID string, or a
                plain numeric incident_id string. When provided, all other
                filters (site_name_like, days_back, status, priority) are
                ignored and a single matching incident is returned.

        Returns:
            JSON string with the matching rows, including incident_id,
            ae_site_name, ae_inverter_name, fault_type, fault_details,
            detected_at, status, priority, daily_revenue_loss_usd,
            ticket_id (UUID of the first dispatch draft), dispatch_sent_at.
        """
        from db.connection import get_connection

        import re as _re

        limit = max(1, min(int(limit or 25), 100))
        days_back = max(0, int(days_back or 7))

        # Resolve ticket_ref to a specific incident_id if provided
        resolved_incident_id = None
        if ticket_ref:
            ticket_ref = ticket_ref.strip()
            tkt_match = _re.match(r'^TKT-(\d+)$', ticket_ref, _re.IGNORECASE)
            uuid_match = _re.match(
                r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
                ticket_ref, _re.IGNORECASE
            )
            if tkt_match:
                resolved_incident_id = int(tkt_match.group(1))
            elif uuid_match:
                try:
                    conn_tmp = get_connection("om")
                    row = conn_tmp.execute(
                        "SELECT incident_id FROM dispatch_log "
                        "WHERE ticket_id::text = ? LIMIT 1",
                        (ticket_ref.lower(),)
                    ).fetchone()
                    conn_tmp.close()
                    resolved_incident_id = row["incident_id"] if row else None
                except Exception:
                    resolved_incident_id = None
            elif ticket_ref.isdigit():
                resolved_incident_id = int(ticket_ref)

            if resolved_incident_id is None:
                return json.dumps({"error": f"Could not resolve ticket_ref: {ticket_ref!r}"})

        clauses = ["i.detected_at::timestamp >= NOW() - (%s * INTERVAL '1 day')"]
        params: list[Any] = [days_back]

        if site_name_like:
            clauses.append("i.ae_site_name ILIKE %s")
            params.append(f"%{site_name_like}%")
        if status:
            clauses.append("i.status = %s")
            params.append(status)
        if status_not:
            clauses.append("i.status <> %s")
            params.append(status_not)
        if priority:
            clauses.append("i.priority = %s")
            params.append(priority)

        if resolved_incident_id is not None:
            where = "i.incident_id = %s"
            params = [resolved_incident_id]
        else:
            where = " AND ".join(clauses)
        if allowed_llcs is not None:
            from core.portfolio import is_complement_scope
            mine = ("i.site_id IN (SELECT site_id FROM site_registry "
                    "WHERE project_co = ANY(%s))")
            if is_complement_scope(allowed_llcs):
                # a ticket with no site is the home portfolio's
                mine = f"({mine} OR i.site_id IS NULL)"
            where += " AND " + mine
            params.append(list(allowed_llcs))

        sql = f"""
            SELECT i.incident_id, i.ae_site_name, i.ae_inverter_name,
                   i.fault_type, i.fault_details, i.detected_at,
                   i.status, i.priority, i.daily_revenue_loss_usd,
                   i.revenue_at_risk_7day_usd, i.gmail_thread_id,
                   i.last_vendor_reply_at,
                   d.ticket_id, d.sent_at AS dispatch_sent_at
              FROM incident_tracker i
              LEFT JOIN LATERAL (
                  SELECT ticket_id::text AS ticket_id, sent_at
                    FROM dispatch_log
                   WHERE incident_id = i.incident_id
                     AND action = 'dispatch_draft'
                   ORDER BY sent_at ASC LIMIT 1
              ) d ON true
             WHERE {where}
             ORDER BY i.detected_at DESC
             LIMIT %s
        """
        params.append(limit)

        try:
            conn = get_connection("om")
        except Exception as e:
            return json.dumps({"error": f"DB unavailable: {e}"})

        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                # RealDictCursor rows: dict(r) gives {col: value} (iterating a RealDictRow
                # yields keys, so dict(zip(cols, r)) would map columns→column-names).
                rows = [dict(r) for r in cur.fetchall()]
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
            for r in rows:
                for k, v in list(r.items()):
                    if hasattr(v, "isoformat"):
                        r[k] = v.isoformat()
            return json.dumps({"rows": rows, "count": len(rows)}, default=str)
        except Exception as e:
            return json.dumps({"error": f"query failed: {e}"})
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @tool
    def query_ae_production(
        site_id: int,
        date: str = "",
        days: int = 7,
    ) -> str:
        """Fetch actual per-inverter kWh production data from AlsoEnergy REST API.

        Use this tool whenever you need NUMERIC energy output per inverter —
        for underperformance analysis, capacity factor comparison, or any
        question that requires actual kWh values.

        IMPORTANT: The PowerTrack MCP chart tools return chart configuration
        metadata, NOT numeric values. This tool calls the BinData v2 REST
        endpoint which is the only reliable source of per-inverter kWh data.

        Args:
            site_id: AlsoEnergy numeric site ID (e.g. 91010 for Entity5).
                     Obtain from get_sites() first if unsure.
            date: ISO date string YYYY-MM-DD for the target day.
                  Defaults to yesterday (most recent complete day).
            days: number of past days to aggregate (1 = single day, 7 = week).
                  Default 7. The result includes daily kWh per inverter for
                  each day plus 7-day averages for comparison.

        Returns:
            JSON with per-inverter rows: name, hardwareId, daily_kwh (list),
            avg_kwh, rated_kw, avg_cf_pct, and a fleet_avg_kwh for comparison.
            Flags underperformers (>20% below fleet average) in the result.
            A null value means UNKNOWN (no reading served for that day) —
            it is NOT zero production; days_unknown counts them per inverter.
        """
        import json as _json
        from datetime import date as _date, timedelta

        # Resolve date range
        try:
            end_d = _date.fromisoformat(date) if date else _date.today() - timedelta(days=1)
        except ValueError:
            end_d = _date.today() - timedelta(days=1)
        start_d = end_d - timedelta(days=max(0, days - 1))
        date_list = [str(start_d + timedelta(days=i)) for i in range((end_d - start_d).days + 1)]

        # Everything below goes through the AlsoEnergy DRIVER — token via
        # the broker (the old inline password grant revoked the O&M
        # parser's shared token on every AE Live query), hardware parsing
        # and BinData via the one shared client. Timezone comes from the
        # equipment map (physical_sites), replacing the hardcoded CDT/PR
        # site sets this tool used to carry.
        tz = "America/Los_Angeles"
        try:
            from core.providers.monitoring.resolver import bindings_for_provider
            for b in bindings_for_provider("alsoenergy"):
                if b.external_site_id == str(site_id) and b.timezone:
                    tz = b.timezone
                    break
        except Exception:
            pass  # map unavailable -> Pacific default, same as before

        try:
            from core.providers.monitoring.alsoenergy import AlsoEnergyDriver
            drv = AlsoEnergyDriver()
        except Exception as e:
            return _json.dumps({"error": f"Cannot initialise AE driver: {e}"})

        try:
            devices = [d for d in drv.discover_devices(str(site_id))
                       if d["device_type"] == "inverter"]
            if not devices:
                return _json.dumps(
                    {"error": "No inverters with energy fields found at this site"})
            inverters = [{
                "hardwareId": int(d["external_device_id"]),
                "name": d["name"] or d["external_device_id"],
                "ratedKw": d["rated_kw"],
            } for d in devices]

            # Per-day BinData through the driver; a missing/unreadable bin
            # is None — UNKNOWN — never 0.0 (a zero reading classifies an
            # inverter as dead and raises a ticket).
            daily_results: dict[int, list] = {i["hardwareId"]: [] for i in inverters}
            for day_str in date_list:
                day_cf = drv.get_daily_cf(str(site_id), _date.fromisoformat(day_str), tz=tz)
                for inv in inverters:
                    entry = day_cf.get(inv["hardwareId"])
                    daily_results[inv["hardwareId"]].append(
                        entry["kwh"] if entry else None)

            result = {
                "site_id": site_id,
                "dates": date_list,
                "timezone": tz,
                **summarize_ae_production(inverters, daily_results),
            }
            return _json.dumps(result, default=str)
        except Exception as e:
            return _json.dumps({"error": f"query_ae_production failed: {e}"})
        finally:
            drv.close()

    @tool
    def query_inverter_fleet_status(only_issues: bool = True, status_filter: str = "") -> str:
        """Return the fleet-wide inverter health matrix from the local SIPP DB.

        SAME data as the dashboard "Inverter Matrix" page — the authoritative list of
        NON-WORKING and UNDERPERFORMING inverters across ALL sites, from the daily
        capacity-factor (CF) brief plus open O&M tickets. ALWAYS use this FIRST for any
        portfolio-wide question about under-/non-performing inverters: it returns every
        flagged inverter in ONE call, so you never miss one or guess which site to check.

        Args:
            only_issues: True (default) → only 'critical'/'warning' rows; False → whole fleet.
            status_filter: 'critical' or 'warning' to restrict; empty = both.
        Returns: JSON {"rows":[...], "count":N, "totals":{...}} per-row: ae_site_name,
            ae_inverter_name, region, project_co, status(critical|warning|normal), note,
            last_cf_pct, last_cf_status, site_avg_cf_pct, open_tickets, critical_tickets,
            worst_ticket_status. CF-first status, identical to /api/inverters.
        """
        from db.connection import get_connection
        sql = """
            SELECT ir.ae_inverter_name, ir.ae_site_name,
                   COALESCE(s.region,'CA') AS region,
                   COALESCE(s.project_co, ir.ae_site_name) AS project_co,
                   ir.last_cf_status, ir.last_cf_pct, ir.site_avg_cf_pct,
                   COUNT(i.incident_id) AS open_tickets,
                   SUM(CASE WHEN i.priority='HIGH_PRIORITY' THEN 1 ELSE 0 END) AS critical_tickets,
                   MAX(i.status) AS worst_ticket_status
              FROM inverter_registry ir
              LEFT JOIN site_registry s ON s.site_id = ir.site_id
              LEFT JOIN incident_tracker i
                ON i.ae_inverter_name = ir.ae_inverter_name AND i.status NOT IN ('CLOSED')
             GROUP BY ir.ae_inverter_name, ir.ae_site_name, s.region, s.project_co,
                      ir.last_cf_status, ir.last_cf_pct, ir.site_avg_cf_pct
             ORDER BY s.region, ir.ae_site_name, ir.ae_inverter_name
        """
        try:
            conn = get_connection("om")
        except Exception as e:
            return json.dumps({"error": f"DB unavailable: {e}"})
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql)
                # RealDictCursor rows: dict(r) gives {col: value}; dict(zip(cols, r))
                # would map columns→column-names because iterating a RealDictRow yields keys.
                raw = [dict(r) for r in cur.fetchall()]
                if allowed_llcs is not None:
                    raw = [d for d in raw if d.get("project_co") in allowed_llcs]
            finally:
                try: cur.close()
                except Exception: pass
        except Exception as e:
            try: conn.close()
            except Exception: pass
            return json.dumps({"error": f"query failed: {e}"})
        finally:
            try: conn.close()
            except Exception: pass

        out, totals = [], {"normal": 0, "warning": 0, "critical": 0}
        for d in raw:
            open_ct = int(d.get("open_tickets") or 0)
            crit_ct = int(d.get("critical_tickets") or 0)
            cf = (d.get("last_cf_status") or "").lower()
            pct, avg = d.get("last_cf_pct"), d.get("site_avg_cf_pct")
            ps = f"{pct:.1f}%" if isinstance(pct, (int, float)) else "?"
            as_ = f"{avg:.1f}%" if isinstance(avg, (int, float)) else "?"
            if cf == "non-working":
                status = "critical"; note = f"CF={ps} (Non-Working)" + (f" + {open_ct} ticket(s)" if open_ct else "")
            elif cf == "underperforming":
                status = "warning"; note = f"CF={ps} (Underperforming, site avg={as_})" + (f" + {open_ct} ticket(s)" if open_ct else "")
            elif cf == "normal":
                status, note = ("normal", "") if open_ct == 0 else ("warning", f"CF={ps} (Normal — recovery?) + {open_ct} open ticket(s)")
            else:
                if open_ct == 0: status, note = "normal", ""
                elif crit_ct > 0: status, note = "critical", f"{open_ct} open ticket(s), {crit_ct} HIGH_PRIORITY"
                else: status, note = "warning", f"{open_ct} open ticket(s)"
            totals[status] += 1
            if only_issues and status == "normal": continue
            if status_filter and status != status_filter.strip().lower(): continue
            out.append({"ae_site_name": d.get("ae_site_name"), "ae_inverter_name": d.get("ae_inverter_name"),
                        "region": d.get("region"), "project_co": d.get("project_co"), "status": status, "note": note,
                        "last_cf_pct": pct, "last_cf_status": d.get("last_cf_status"), "site_avg_cf_pct": avg,
                        "open_tickets": open_ct, "critical_tickets": crit_ct,
                        "worst_ticket_status": d.get("worst_ticket_status")})
        return json.dumps({"rows": out, "count": len(out), "totals": totals}, default=str)

    if allowed_llcs is not None and not _powertrack_open_to(allowed_llcs):
        # query_ae_production hits the live AlsoEnergy account for ANY site id —
        # not safely scopeable, so restricted sessions don't get it.
        return [query_om_incident_tracker, query_inverter_fleet_status]
    return [query_om_incident_tracker, query_ae_production, query_inverter_fleet_status]

# ── Schema sanitization ──────────────────────────────────────────────────────

def _strip_int_enums(node: Any) -> None:
    """Recursively remove `enum` constraints where the values are integers.

    Gemini's function-calling schema only accepts string enums; the PowerTrack
    MCP server declares int enums (e.g. {0,1,5,15,60,1440} for chart bin sizes)
    which causes pydantic validation to fail at agent-construction time.
    Stripping the enum lets Gemini pass any integer; the MCP server still
    validates server-side.
    """
    if isinstance(node, dict):
        enum_vals = node.get("enum")
        if isinstance(enum_vals, list) and enum_vals and all(isinstance(v, int) for v in enum_vals):
            del node["enum"]
        for v in node.values():
            _strip_int_enums(v)
    elif isinstance(node, list):
        for v in node:
            _strip_int_enums(v)

def _extract_message_text(content: Any) -> str:
    """Pull the human-readable text out of a LangChain/Gemini message ``content``.

    Gemini messages arrive with content as either a plain string OR a list of
    parts like ``[{"type": "text", "text": "..."}, {"type": "tool_use", ...}]``.
    Walk the structure and join all text parts.
    """
    if not content:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    chunks.append(part["text"])
                elif isinstance(part.get("text"), str):
                    chunks.append(part["text"])
        return "\n".join(c for c in chunks if c)
    return str(content)

def _sanitize_tools_for_gemini(tools: list) -> list:
    """Apply schema fixups so Gemini's strict schema-to-functioncall conversion
    succeeds for every MCP tool.
    """
    for t in tools:
        schema = getattr(t, "args_schema", None)
        if isinstance(schema, dict):
            _strip_int_enums(schema)
    return tools

# ── AEAnalyst ─────────────────────────────────────────────────────────────────

def _build_system_prompt(query: str = "", allowed_llcs: set | None = None) -> RenderedPrompt:
    """Build the AE analyst system prompt with site mapping from config files.

    Reads config/entities.json and config/sites.json to build the
    short-name → AE site name mapping dynamically, so adding a new site
    only requires a config change.

    If *query* is provided, semantically relevant recent incidents are
    injected into the prompt via RAG so the agent has context without
    needing an extra tool call.
    """
    # ── Load entity → short_name mapping ───────────────────────────────────
    entity_map: dict[str, str] = {}  # entity_id → short_name
    # config_loader, not a direct path: the tracked config/entities.json holds
    # only "CHANGE_ME Solar LLC", so reading it directly built the entity map
    # from placeholders and the AE agent silently lost every real entity name.
    from core.config_loader import config_path
    entities_path = config_path("entities.json")
    try:
        with open(entities_path, encoding="utf-8") as f:
            for ent in json.load(f).get("entities", []):
                if allowed_llcs is not None and ent.get("legal_name") not in allowed_llcs:
                    continue  # Phase 8: scoped session — hide other portfolios
                entity_map[ent["id"]] = ent.get("short_name", ent.get("legal_name", ""))
    except Exception as e:
        logger.warning("Could not load entities.json for AE prompt: %s", e)

    # ── Group sites by entity short_name ───────────────────────────────────
    site_groups: dict[str, list[str]] = {}  # short_name → [monitoring_system_name, ...]
    sites_path = config_path("sites.json")
    try:
        with open(sites_path, encoding="utf-8") as f:
            for site in json.load(f).get("sites", []):
                if allowed_llcs is not None and site.get("entity_id", "") not in entity_map:
                    # A scoped session's map holds only its own entities. Filing
                    # the rest under "Unknown" listed every other portfolio's
                    # site names in the prompt.
                    continue
                short = entity_map.get(site.get("entity_id", ""), "Unknown")
                ae_name = site.get("monitoring_system_name") or ""
                if not ae_name:
                    continue  # non-AlsoEnergy asset (e.g. residential/Enphase) — skip
                site_groups.setdefault(short, []).append(ae_name)
    except Exception as e:
        logger.warning("Could not load sites.json for AE prompt: %s", e)

    # ── Build mapping lines ────────────────────────────────────────────────
    mapping_lines: list[str] = []
    for short, ae_names in sorted(site_groups.items()):
        count = len(ae_names)
        if count == 1:
            mapping_lines.append(f'- "{short}" → "{ae_names[0]}"')
        else:
            mapping_lines.append(f'- "{short}" → {count} sites: ' + ", ".join(f'"{n}"' for n in ae_names))

    mapping_block = "\n".join(mapping_lines) if mapping_lines else "  (no site config found — rely on get_sites())"

    # RAG: inject semantically relevant recent incidents
    incidents_block = ""
    try:
        from core.rag_retriever import retrieve_recent_incidents
        # Incident documents are indexed without an owner (scope_key NULL =
        # global), so retrieval cannot be narrowed to a portfolio: a scoped
        # session gets none rather than another portfolio's tickets.
        from core.portfolio import identifying_terms, is_complement_scope, text_matcher
        if allowed_llcs is None:
            incidents = retrieve_recent_incidents(query or "solar inverter fault alert", k=10)
        elif is_complement_scope(allowed_llcs):
            # Everything except the left-out entities: keep the incidents that
            # do not name one of them.
            rx = text_matcher(identifying_terms(allowed_llcs.excluded))
            incidents = [r for r in retrieve_recent_incidents(
                query or "solar inverter fault alert", k=10)
                if rx is None or not rx.search(str(r.get("content") or ""))]
        else:
            incidents = []
        if incidents:
            incidents_block = "\n".join(f"  - {r['content']}" for r in incidents)
            logger.debug("RAG: injected %d incident contexts into AE prompt", len(incidents))
    except Exception:
        pass  # graceful degradation

    # The instructions are config/prompts/ae_system.md; everything passed here
    # is data (the scoped LLC list, the site mapping, retrieved incidents).
    return render(
        "ae_system",
        # The RESTRICTED wording says PowerTrack is disabled; a session that
        # keeps PowerTrack gets the ordinary wording over its own site map.
        allowed_llcs=(", ".join(sorted(allowed_llcs))
                      if allowed_llcs is not None and not _powertrack_open_to(allowed_llcs)
                      else None),
        site_mapping=mapping_block,
        incidents=incidents_block,
    )

# Lazily built on first AEAnalyst instantiation; avoids import-time DB/config access.
_SYSTEM_PROMPT: str | None = None

def _get_system_prompt() -> str:
    global _SYSTEM_PROMPT
    if _SYSTEM_PROMPT is None:
        _SYSTEM_PROMPT = _build_system_prompt()
    return _SYSTEM_PROMPT

# Keep the name for any external references (e.g. tests).
SYSTEM_PROMPT = property(_get_system_prompt)  # type: ignore[assignment]

class AEAnalyst:
    """Thin wrapper that runs a Gemini + LangGraph ReAct agent against
    the PowerTrack MCP server plus a local incident_tracker tool.
    """

    def _thinking_kwargs(self) -> dict:
        """ChatGoogleGenerativeAI kwargs for the "ae_chat" task's thinking level.
        temperature is never sent (ignored on Gemini 3.x)."""
        from core.llm_client import resolve_thinking_level
        level = resolve_thinking_level(self.model_name, self.thinking_level)
        return {"thinking_config": {"thinking_level": level}} if level else {}

    def __init__(self, config: Optional[dict] = None):
        self.cfg = config or _load_llm_config()
        from core.llm_client import LLMConfig
        _tasks = LLMConfig(gemini_model=self.cfg.get("gemini_model") or LLMConfig().gemini_model,
                           tasks=self.cfg.get("tasks") or {})
        self.model_name, self.thinking_level = _tasks.task_settings("ae_chat")

        mcp_servers = self.cfg.get("mcp_servers", {})
        powertrack = mcp_servers.get("powertrack", {})
        self.mcp_server_config = _resolve_mcp_server_config(powertrack, server_key="powertrack")
        if self.mcp_server_config is None:
            logger.warning(
                "PowerTrack MCP URL not configured — set mcp_servers.powertrack.url "
                "in config/llm.json or MCP_POWERTRACK_URL in the environment."
            )

        # sipp_db MCP server (stdio transport — local FastMCP process)
        sipp_db_block = mcp_servers.get("sipp_db", {})
        self.sipp_db_server_config = self._resolve_stdio_server_config(sipp_db_block)
        if self.sipp_db_server_config is None:
            logger.info(
                "sipp_db MCP server not configured — DB tools unavailable. "
                "Add mcp_servers.sipp_db to config/llm.json."
            )

    @staticmethod
    def _resolve_stdio_server_config(block: dict) -> Optional[dict]:
        """Resolve a stdio MCP server config block into MultiServerMCPClient shape.

        Returns None if command is not configured.
        """
        command = block.get("command")
        if not command:
            return None
        # Use the SAME interpreter that runs the app so the stdio server starts
        # even when bare "python" isn't on PATH (e.g. python3-only environments).
        if command in ("python", "python3"):
            import sys as _sys
            command = _sys.executable or command
        cfg: dict[str, Any] = {
            "command": command,
            "transport": "stdio",
        }
        args = block.get("args")
        if args:
            cfg["args"] = args
        # Inherit the parent environment so the stdio server receives DB creds
        # (DB_HOST/PORT/USER/PASSWORD, DB_READONLY_*). MCP's default stdio env is a
        # minimal allow-list that omits them; config-provided env overrides.
        merged_env = {**os.environ}
        if block.get("env"):
            merged_env.update(block["env"])
        cfg["env"] = merged_env
        return cfg

    # ── Async core ────────────────────────────────────────────────────────────

    async def _build_agent(self, question: str = "", allowed_llcs: set | None = None):
        if allowed_llcs is not None and not _powertrack_open_to(allowed_llcs):
            # Phase 8 restricted session: the PowerTrack MCP account is
            # portfolio-wide, so MCP (and the sipp_db raw-SQL server) are
            # disabled entirely — scoped local tools only.
            api_key = os.environ.get("GEMINI_API_KEY") or self.cfg.get("gemini_api_key")
            if not api_key:
                raise RuntimeError("GEMINI_API_KEY is not set.")
            from langchain_google_genai import ChatGoogleGenerativeAI
            from langgraph.prebuilt import create_react_agent, ToolNode
            tools = list(_build_local_tools(allowed_llcs=allowed_llcs))
            logger.info("AEAnalyst RESTRICTED session: MCP disabled, %d scoped local tools",
                        len(tools))
            tool_node = ToolNode(tools, handle_tool_errors=True)
            model = ChatGoogleGenerativeAI(model=self.model_name,
                                           google_api_key=api_key,
                                           **self._thinking_kwargs())
            system_prompt = _build_system_prompt(query=question, allowed_llcs=allowed_llcs)
            return create_react_agent(model, tool_node, prompt=str.__str__(system_prompt)), tools

        if self.mcp_server_config is None:
            raise RuntimeError(
                "PowerTrack MCP URL is not configured. "
                "Set mcp_servers.powertrack.url in config/llm.json or the "
                "MCP_POWERTRACK_URL env var."
            )

        api_key = os.environ.get("GEMINI_API_KEY") or self.cfg.get("gemini_api_key")
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not set.")

        from langchain_google_genai import ChatGoogleGenerativeAI
        from langchain_mcp_adapters.client import MultiServerMCPClient
        from langgraph.prebuilt import create_react_agent, ToolNode

        # Build MCP server map: always powertrack, optionally sipp_db
        mcp_servers_map = {"powertrack": self.mcp_server_config}
        # Raw SQL over the databases is for a full-access session only: a
        # session with a restricted portfolio left out keeps PowerTrack (see
        # _powertrack_open_to) but never the unfiltered database server.
        if self.sipp_db_server_config is not None and allowed_llcs is None:
            mcp_servers_map["sipp_db"] = self.sipp_db_server_config

        self._mcp_client = MultiServerMCPClient(mcp_servers_map)
        try:
            mcp_tools = await self._mcp_client.get_tools()
        except Exception as exc:
            # A failing optional server (e.g. sipp_db) must NOT take down the core
            # PowerTrack flow — fall back to powertrack-only.
            if "sipp_db" in mcp_servers_map:
                logger.warning("sipp_db MCP server failed (%s); falling back to powertrack only", exc)
                self._mcp_client = MultiServerMCPClient({"powertrack": self.mcp_server_config})
                mcp_tools = await self._mcp_client.get_tools()
            else:
                raise
        mcp_tools = _sanitize_tools_for_gemini(list(mcp_tools))
        local_tools = _build_local_tools(allowed_llcs=allowed_llcs)
        tools = mcp_tools + list(local_tools)
        sipp_db_note = " + sipp_db" if "sipp_db" in mcp_servers_map else ""
        logger.info(
            "AEAnalyst: %d MCP tools (powertrack%s) + %d local tools loaded",
            len(mcp_tools), sipp_db_note, len(local_tools),
        )

        # Wrap tools so failures (404, auth, etc.) come back to the LLM as a
        # tool message instead of raising — the model can then try a different
        # tool. Without this, one broken endpoint kills the whole conversation.
        tool_node = ToolNode(tools, handle_tool_errors=True)

        model = ChatGoogleGenerativeAI(
            model=self.model_name,
            google_api_key=api_key,
            **self._thinking_kwargs(),
        )

        # Build query-aware system prompt (includes RAG incident context)
        if allowed_llcs is not None:
            system_prompt = _build_system_prompt(query=question, allowed_llcs=allowed_llcs)
        else:
            system_prompt = _build_system_prompt(query=question) if question else _get_system_prompt()
        agent = create_react_agent(model, tool_node, prompt=str.__str__(system_prompt))
        return agent, tools

    async def answer(self, question: str, max_steps: int = 8,
                     history: list | None = None,
                     allowed_llcs: set | None = None) -> dict:
        """Run the ReAct loop and return {answer, tool_trace}."""
        try:
            agent, _tools = await self._build_agent(question=question,
                                                    allowed_llcs=allowed_llcs)
        except Exception as e:
            logger.exception("AEAnalyst setup failed")
            return {
                "answer": f"AlsoEnergy live mode is unavailable: {e}",
                "tool_trace": [],
                "error": str(e),
            }

        try:
            # Build message list with prior conversation history
            from langchain_core.messages import HumanMessage, AIMessage
            prior = []
            for t in (history or [])[-6:]:
                if t.get("role") == "user":
                    prior.append(HumanMessage(content=t.get("content", "")))
                else:
                    prior.append(AIMessage(content=t.get("content", "")))
            messages = prior + [HumanMessage(content=question)]

            result = await agent.ainvoke(
                {"messages": messages},
                config={"recursion_limit": max_steps * 4},
            )
        except Exception as e:
            logger.exception("AEAnalyst agent invocation failed")
            return {
                "answer": f"The AE agent hit an error: {e}",
                "tool_trace": [],
                "error": str(e),
            }

        messages = result.get("messages", []) if isinstance(result, dict) else []
        final_text = ""
        trace: list[dict] = []
        for m in messages:
            role = getattr(m, "type", None) or getattr(m, "role", "")
            content = getattr(m, "content", "")
            text_value = _extract_message_text(content)
            tool_calls = getattr(m, "tool_calls", None) or []
            for tc in tool_calls:
                trace.append({
                    "tool": (tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", "")),
                    "args": (tc.get("args") if isinstance(tc, dict) else getattr(tc, "args", {})),
                })
            if role in ("ai", "assistant") and text_value.strip():
                final_text = text_value
            elif role == "tool":
                preview = text_value or str(content)
                if trace:
                    trace[-1]["result_preview"] = (preview[:300] + "…") if len(preview) > 300 else preview

        return {
            "answer": final_text or "(no answer produced)",
            "tool_trace": trace,
        }

    # ── Sync wrapper for non-async callers ────────────────────────────────────

    def answer_sync(self, question: str, max_steps: int = 8,
                    history: list | None = None,
                    allowed_llcs: set | None = None) -> dict:
        return asyncio.run(self.answer(question, max_steps=max_steps,
                                       history=history,
                                       allowed_llcs=allowed_llcs))

    # ── Diagnostic helper ─────────────────────────────────────────────────────

    async def list_tools(self, include_mcp: bool = True, include_local: bool = True) -> list[str]:
        """List the tool names this analyst can call (MCP + local).

        Does NOT require GEMINI_API_KEY — only needs the MCP URL.
        """
        names: list[str] = []
        if include_mcp:
            if self.mcp_server_config is None:
                names.append("<error: MCP URL not configured>")
            else:
                try:
                    from langchain_mcp_adapters.client import MultiServerMCPClient
                    client = MultiServerMCPClient({"powertrack": self.mcp_server_config})
                    mcp_tools = await client.get_tools()
                    names.extend(t.name for t in mcp_tools)
                except Exception as e:
                    # Unwrap ExceptionGroup / TaskGroup to surface the real cause
                    chain = []
                    cur: BaseException | None = e
                    while cur is not None:
                        chain.append(f"{type(cur).__name__}: {cur}")
                        excs = getattr(cur, "exceptions", None)
                        if excs:
                            for sub in excs:
                                chain.append(f"  >> {type(sub).__name__}: {sub}")
                            cur = excs[0] if excs else None
                        else:
                            cur = cur.__cause__ or cur.__context__
                            if cur in chain:
                                break
                    names.append("<MCP error: " + " | ".join(chain[:5]) + ">")
        if include_local:
            names.extend(t.name for t in _build_local_tools())
        return names
