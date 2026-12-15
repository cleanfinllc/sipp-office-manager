"""E1 — Multi-SPV Cost Allocation Engine."""
from __future__ import annotations

import json


def get_allocation_weights(conn, method: str, cost_type: str) -> dict[str, float]:
    """Compute {project_co: weight} for the given allocation method.

    Methods:
        by_kw: proportional to system DC capacity (kW)
        by_site_count: equal weight per site
        by_revenue: proportional to prior-year PPA revenue
        fixed_pct: use explicit weights from cost_allocation_rules table
    """
    if method == "fixed_pct":
        row = conn.execute(
            "SELECT weights FROM cost_allocation_rules WHERE source_cost_type = %s AND method = 'fixed_pct' AND active = TRUE LIMIT 1",
            (cost_type,),
        ).fetchone()
        if row and row["weights"]:
            w = row["weights"] if isinstance(row["weights"], dict) else json.loads(row["weights"])
            total = sum(w.values()) or 1
            return {k: v / total for k, v in w.items()}
        return {}

    elif method == "by_kw":
        rows = conn.execute(
            "SELECT project_co, SUM(system_capacity_kw) AS kw FROM site_registry GROUP BY project_co"
        ).fetchall()
        total = sum(float(r["kw"] or 0) for r in rows) or 1
        return {r["project_co"]: float(r["kw"] or 0) / total for r in rows}

    elif method == "by_site_count":
        rows = conn.execute(
            "SELECT project_co, COUNT(*) AS cnt FROM site_registry GROUP BY project_co"
        ).fetchall()
        total = sum(int(r["cnt"] or 0) for r in rows) or 1
        return {r["project_co"]: int(r["cnt"] or 0) / total for r in rows}

    elif method == "by_revenue":
        rows = conn.execute(
            "SELECT project_co, SUM(total_amount) AS rev FROM ppa_invoices "
            "WHERE invoice_year = EXTRACT(YEAR FROM CURRENT_DATE) - 1 GROUP BY project_co"
        ).fetchall()
        total = sum(float(r["rev"] or 0) for r in rows) or 1
        return {r["project_co"]: float(r["rev"] or 0) / total for r in rows}

    return {}


def allocate_cost(total_amount: float, weights: dict[str, float]) -> dict[str, float]:
    """Distribute total_amount across LLCs by weights, ensuring sum == total."""
    result = {}
    running = 0.0
    llcs = list(weights.keys())
    for i, llc in enumerate(llcs):
        if i == len(llcs) - 1:
            result[llc] = round(total_amount - running, 2)
        else:
            share = round(total_amount * weights[llc], 2)
            result[llc] = share
            running += share
    return result


def compute_budget_variance(conn, year: int, project_co: str | None = None) -> list[dict]:
    """Compute budget vs actual for a given year, optionally filtered by LLC."""
    llc_filter = "AND b.project_co = %s" if project_co else ""
    params: list = [year]
    if project_co:
        params.append(project_co)

    rows = conn.execute(
        f"""SELECT b.project_co, b.line_item, b.period_month, b.amount AS budget,
            COALESCE(a.actual, 0) AS actual
            FROM budget b
            LEFT JOIN LATERAL (
                SELECT SUM(amount) AS actual FROM cash_payments
                WHERE project_co = b.project_co
                  AND EXTRACT(YEAR FROM month::date) = %s
                  AND (%s IS NULL OR EXTRACT(MONTH FROM month::date) = b.period_month)
                  AND payment_type ILIKE '%%' || b.line_item || '%%'
            ) a ON TRUE
            WHERE b.budget_year = %s {llc_filter}
            ORDER BY b.project_co, b.line_item, b.period_month""",
        params,
    ).fetchall()

    result = []
    for r in rows:
        budget = float(r["budget"] or 0)
        actual = float(r["actual"] or 0)
        variance = actual - budget
        result.append({
            "project_co": r["project_co"],
            "line_item": r["line_item"],
            "period_month": r["period_month"],
            "budget": budget,
            "actual": actual,
            "variance": round(variance, 2),
            "variance_pct": round(variance / budget * 100, 1) if budget else 0,
        })
    return result
