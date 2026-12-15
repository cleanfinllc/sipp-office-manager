#!/usr/bin/env python3
"""SIPP Read-Only DB MCP Server — FastMCP (stdio transport).

Exposes curated read-only tools over the SIPP PostgreSQL databases.
Connects as `sipp_readonly` (GRANT SELECT only) when available,
otherwise falls back to the default `sipp_app` role.

Tools:
  - get_underperforming_inverters: fleet-wide inverter health matrix
  - get_open_tickets: O&M incident tracker (open tickets)
  - get_ppa_revenue: PPA revenue from the data warehouse
  - run_readonly_sql: constrained raw SELECT (rejects writes/DDL)
  - invoice_lifecycle / site_performance / ticket_status: the orchestrator's
    own lookups (core/orchestrator/lookups.py), so an MCP client gets the
    same answers as the dashboard chat — near-miss invoice numbers included

Usage (stdio):
    python mcp_servers/sipp_db_server.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import structlog
from typing import Any

# Auto-load .env when running locally
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Prefer a dedicated read-only DB role when configured (least privilege).
# scripts/create_readonly_role.py provisions `sipp_readonly`; deployment sets
# DB_READONLY_USER / DB_READONLY_PASSWORD so this server connects with it,
# falling back to the default app role when unset.
if os.environ.get("DB_READONLY_USER"):
    os.environ["DB_USER"] = os.environ["DB_READONLY_USER"]
    if os.environ.get("DB_READONLY_PASSWORD"):
        os.environ["DB_PASSWORD"] = os.environ["DB_READONLY_PASSWORD"]

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent.parent))
from core.logging_config import configure_logging
configure_logging()

logger = structlog.get_logger("sipp_db_mcp")

# ── Database connection helper ────────────────────────────────────────────────

def _get_conn(db_key: str = "om"):
    """Get a read-only PostgreSQL connection via db.connection."""
    from db.connection import get_connection
    return get_connection(db_key)

def _query_json(conn, sql: str, params: tuple = ()) -> str:
    """Execute a SELECT and return JSON {rows, count}."""
    try:
        cur = conn.cursor()
        try:
            cur.execute(sql, params)
            rows = []
            for r in cur.fetchall():
                # RealDictCursor → dict(r) gives {col: value}; dict(zip(cols, r))
                # would map columns→column-names (iterating a RealDictRow yields keys).
                row = dict(r)
                for k, v in list(row.items()):
                    if hasattr(v, "isoformat"):
                        row[k] = v.isoformat()
                    elif hasattr(v, "__float__"):
                        row[k] = float(v)
                rows.append(row)
            return json.dumps({"rows": rows, "count": len(rows)}, default=str)
        finally:
            try:
                cur.close()
            except Exception:
                pass
    except Exception as e:
        return json.dumps({"error": f"query failed: {e}"})

# ── FastMCP server ───────────────────────────────────────────────────────────

from fastmcp import FastMCP

mcp = FastMCP("SIPP DB (read-only)")

@mcp.tool
def get_underperforming_inverters(
    only_issues: bool = True,
    status_filter: str = "",
) -> str:
    """Return the fleet-wide inverter health matrix from the SIPP DB.

    SAME data as the dashboard Inverter Matrix page — the authoritative list
    of NON-WORKING and UNDERPERFORMING inverters across ALL sites. Use this
    for any portfolio-wide question about inverter health.

    Args:
        only_issues: True (default) → only critical/warning rows.
            False → whole fleet including normal.
        status_filter: 'critical' or 'warning' to restrict; empty = both.

    Returns:
        JSON {"rows": [...], "count": N, "totals": {...}} with per-row:
        ae_site_name, ae_inverter_name, region, project_co, status,
        note, last_cf_pct, last_cf_status, site_avg_cf_pct, open_tickets,
        critical_tickets, worst_ticket_status.
    """
    sql = """
        SELECT ir.ae_inverter_name, ir.ae_site_name,
               COALESCE(s.region, 'CA') AS region,
               COALESCE(s.project_co, ir.ae_site_name) AS project_co,
               ir.last_cf_status, ir.last_cf_pct, ir.site_avg_cf_pct,
               COUNT(i.incident_id) AS open_tickets,
               SUM(CASE WHEN i.priority = 'HIGH_PRIORITY' THEN 1 ELSE 0 END)
                   AS critical_tickets,
               MAX(i.status) AS worst_ticket_status
          FROM inverter_registry ir
          LEFT JOIN site_registry s ON s.site_id = ir.site_id
          LEFT JOIN incident_tracker i
            ON i.ae_inverter_name = ir.ae_inverter_name
           AND i.status NOT IN ('CLOSED')
         GROUP BY ir.ae_inverter_name, ir.ae_site_name, s.region, s.project_co,
                  ir.last_cf_status, ir.last_cf_pct, ir.site_avg_cf_pct
         ORDER BY s.region, ir.ae_site_name, ir.ae_inverter_name
    """
    try:
        conn = _get_conn("om")
    except Exception as e:
        return json.dumps({"error": f"DB unavailable: {e}"})

    try:
        result = _query_json(conn, sql)
        data = json.loads(result)
        if "error" in data:
            return result

        out: list[dict[str, Any]] = []
        totals: dict[str, int] = {"normal": 0, "warning": 0, "critical": 0}
        for d in data["rows"]:
            open_ct = int(d.get("open_tickets") or 0)
            crit_ct = int(d.get("critical_tickets") or 0)
            cf = (d.get("last_cf_status") or "").lower()
            pct, avg = d.get("last_cf_pct"), d.get("site_avg_cf_pct")
            ps = f"{pct:.1f}%" if isinstance(pct, (int, float)) else "?"
            as_ = f"{avg:.1f}%" if isinstance(avg, (int, float)) else "?"

            if cf == "non-working":
                status = "critical"
                note = f"CF={ps} (Non-Working)"
                if open_ct:
                    note += f" + {open_ct} ticket(s)"
            elif cf == "underperforming":
                status = "warning"
                note = f"CF={ps} (Underperforming, site avg={as_})"
                if open_ct:
                    note += f" + {open_ct} ticket(s)"
            elif cf == "normal":
                if open_ct == 0:
                    status, note = "normal", ""
                else:
                    status = "warning"
                    note = f"CF={ps} (Normal — recovery?) + {open_ct} open ticket(s)"
            else:
                if open_ct == 0:
                    status, note = "normal", ""
                elif crit_ct > 0:
                    status = "critical"
                    note = f"{open_ct} open ticket(s), {crit_ct} HIGH_PRIORITY"
                else:
                    status = "warning"
                    note = f"{open_ct} open ticket(s)"

            totals[status] += 1
            if only_issues and status == "normal":
                continue
            if status_filter and status != status_filter.strip().lower():
                continue

            out.append({
                "ae_site_name": d.get("ae_site_name"),
                "ae_inverter_name": d.get("ae_inverter_name"),
                "region": d.get("region"),
                "project_co": d.get("project_co"),
                "status": status,
                "note": note,
                "last_cf_pct": pct,
                "last_cf_status": d.get("last_cf_status"),
                "site_avg_cf_pct": avg,
                "open_tickets": open_ct,
                "critical_tickets": crit_ct,
                "worst_ticket_status": d.get("worst_ticket_status"),
            })

        return json.dumps({
            "rows": out,
            "count": len(out),
            "totals": totals,
        }, default=str)
    finally:
        try:
            conn.close()
        except Exception:
            pass

@mcp.tool
def get_open_tickets(
    days_back: int = 90,
    status_not: str = "CLOSED",
    site_name_like: str = "",
    limit: int = 50,
) -> str:
    """Search SIPP O&M incident tracker for historical inverter incidents.

    Args:
        days_back: Return incidents detected within this many days (default 90).
        status_not: Exclude rows with this status. Default 'CLOSED' (open only).
            Pass empty string for all statuses.
        site_name_like: Substring to match site name (e.g. 'Entity1'). Empty = all.
        limit: Max rows (default 50, cap 200).

    Returns:
        JSON {rows: [...], count: N} with incident details.
    """
    limit = max(1, min(int(limit or 50), 200))
    days_back = max(0, int(days_back or 90))

    clauses = ["i.detected_at::timestamp >= NOW() - (%s * INTERVAL '1 day')"]
    params: list[Any] = [days_back]

    if status_not:
        clauses.append("i.status <> %s")
        params.append(status_not)
    if site_name_like:
        clauses.append("i.ae_site_name ILIKE %s")
        params.append(f"%{site_name_like}%")

    where = " AND ".join(clauses)

    sql = f"""
        SELECT i.incident_id, i.ae_site_name, i.ae_inverter_name,
               i.fault_type, i.fault_details, i.detected_at,
               i.status, i.priority, i.daily_revenue_loss_usd,
               i.revenue_at_risk_7day_usd,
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
        conn = _get_conn("om")
    except Exception as e:
        return json.dumps({"error": f"DB unavailable: {e}"})

    try:
        return _query_json(conn, sql, tuple(params))
    finally:
        try:
            conn.close()
        except Exception:
            pass

@mcp.tool
def get_ppa_revenue(
    start_date: str = "",
    end_date: str = "",
    project_co: str = "",
    limit: int = 100,
) -> str:
    """Query PPA revenue data from the SIPP data warehouse.

    Args:
        start_date: Start date filter (YYYY-MM-DD). Defaults to start of current year.
        end_date: End date filter (YYYY-MM-DD). Defaults to today.
        project_co: Filter by Project Co (exact match). Empty = all.
        limit: Max rows (default 100, cap 500).

    Returns:
        JSON {rows: [...], count: N} with monthly PPA revenue details.
    """
    from datetime import date

    limit = max(1, min(int(limit or 100), 500))
    today = date.today()
    if not start_date:
        start_date = f"{today.year}-01-01"
    if not end_date:
        end_date = today.isoformat()

    def _ym(d: str) -> int:
        # "YYYY-MM-DD" or "YYYY-MM" → YYYYMM integer for range comparison
        parts = d.split("-")
        year = int(parts[0])
        mo = int(parts[1]) if len(parts) > 1 else 1
        return year * 100 + mo

    clauses = ["(invoice_year * 100 + invoice_month) >= %s",
               "(invoice_year * 100 + invoice_month) <= %s"]
    params: list[Any] = [_ym(start_date), _ym(end_date)]

    if project_co:
        clauses.append("project_co = %s")
        params.append(project_co)

    where = " AND ".join(clauses)

    # monthly_pnl columns: project_co, invoice_year, invoice_month,
    # ppa_revenue, kwh_usage, om_cost, net_income
    sql = f"""
        SELECT project_co, invoice_year, invoice_month,
               ppa_revenue, kwh_usage, om_cost, net_income
          FROM monthly_pnl
         WHERE {where}
         ORDER BY invoice_year DESC, invoice_month DESC, project_co
         LIMIT %s
    """
    params.append(limit)

    try:
        conn = _get_conn("office_manager")
    except Exception as e:
        return json.dumps({"error": f"DB unavailable: {e}"})

    try:
        return _query_json(conn, sql, tuple(params))
    finally:
        try:
            conn.close()
        except Exception:
            pass

@mcp.tool
def run_readonly_sql(sql: str, row_limit: int = 200) -> str:
    """Execute a read-only SQL query against the SIPP database.

    ONLY single SELECT statements are allowed — no INSERT, UPDATE, DELETE,
    CREATE, DROP, ALTER, TRUNCATE, or any writes/DDL. The query runs in the
    'om' database with a row limit cap.

    Args:
        sql: The SQL query to execute. Must be a single SELECT statement.
        row_limit: Maximum rows to return (default 200, cap 500).

    Returns:
        JSON {rows: [...], count: N} or {error: "..."}.
    """
    row_limit = max(1, min(int(row_limit or 200), 500))

    # ── Guard: reject anything but SELECT ────────────────────────────────
    normalised = sql.strip().rstrip(";").strip()
    if not normalised.upper().startswith("SELECT"):
        return json.dumps({"error": "Only SELECT statements are allowed."})

    # Reject multiple statements
    if ";" in normalised:
        return json.dumps({"error": "Only a single statement is allowed."})

    # Reject forbidden keywords (writes, DDL, privilege escalation)
    forbidden = re.compile(
        r"\b(INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|TRUNCATE|GRANT|REVOKE|"
        r"COPY|EXECUTE|EXEC|CALL|DO|SET|RESET|ABORT|CHECKPOINT|CLUSTER|"
        r"COMMENT|DISCARD|IMPORT|LOCK|NOTIFY|PREPARE|REASSIGN|REFRESH|"
        r"REINDEX|RELEASE|SAVEPOINT|SECURITY|UNLISTEN|VACUUM)\b",
        re.IGNORECASE,
    )
    if forbidden.search(normalised):
        return json.dumps({"error": "Only SELECT statements are allowed."})

    # Append LIMIT if not present
    if not re.search(r"\bLIMIT\s+\d+", normalised, re.IGNORECASE):
        normalised += f" LIMIT {row_limit}"

    try:
        conn = _get_conn("om")
    except Exception as e:
        return json.dumps({"error": f"DB unavailable: {e}"})

    try:
        return _query_json(conn, normalised)
    finally:
        try:
            conn.close()
        except Exception:
            pass

# ── Orchestrator lookups (core/orchestrator) ─────────────────────────────────
# One code path with the dashboard chat. Read-only; the mailbox is not searched
# here (this server has no mail credentials by design).

@mcp.tool
def invoice_lifecycle(vendor: str, invoice_number: str) -> str:
    """Where a vendor invoice stands: AP intake/approval/filing, the O&M cost
    record and payment evidence, with near-miss numbers (typos) when the exact
    number is not found.

    Args:
        vendor: vendor name as written (any spelling).
        invoice_number: the invoice number.
    """
    from core.orchestrator import lookups
    try:
        with _get_conn("ap") as ap, _get_conn("om") as om:
            return json.dumps(lookups.invoice_lifecycle(
                vendor=vendor, invoice_number=invoice_number, ap_conn=ap, om_conn=om),
                default=str)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": f"invoice_lifecycle failed: {e}"})


@mcp.tool
def site_performance(site: str, days: int = 7) -> str:
    """Capacity-factor performance of every inverter at one site over N days:
    which are flagged and the open O&M tickets on each.

    Args:
        site: site / LLC / project name.
        days: look-back window in days (default 7).
    """
    from core.orchestrator import lookups
    try:
        with _get_conn("om") as om:
            return json.dumps(lookups.site_performance(site=site, om_conn=om,
                                                       days=max(1, min(int(days), 90))),
                              default=str)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": f"site_performance failed: {e}"})


@mcp.tool
def ticket_status(incident_id: int) -> str:
    """One O&M ticket: status, vendor, dispatch/reply dates, days silent and the
    case agent's latest proposals.

    Args:
        incident_id: the ticket number.
    """
    from core.orchestrator import lookups
    try:
        with _get_conn("om") as om:
            return json.dumps(lookups.ticket_status(incident_id=int(incident_id), om_conn=om),
                              default=str)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": f"ticket_status failed: {e}"})


# ── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run()  # stdio transport by default