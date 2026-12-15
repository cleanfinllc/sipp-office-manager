"""A2 — Performance Ratio & Yield Gap Calculator."""
from __future__ import annotations

def compute_pr(actual_kwh: float, expected_kwh: float, poa_irradiance_kwh: float = 0,
               system_capacity_kw: float = 0) -> dict:
    """Compute Performance Ratio and yield gap."""
    if expected_kwh <= 0:
        return {"pr_pct": 0, "yield_gap_pct": 0, "actual_kwh": actual_kwh, "expected_kwh": 0}
    pr_pct = (actual_kwh / expected_kwh) * 100.0
    yield_gap_pct = 100.0 - pr_pct
    return {
        "pr_pct": round(pr_pct, 1),
        "yield_gap_pct": round(yield_gap_pct, 1),
        "actual_kwh": actual_kwh,
        "expected_kwh": expected_kwh,
    }

def compute_monthly_pr(conn, project_co: str, year: int, month: int) -> dict:
    """Compute PR for a site/month from DB data."""
    period = f"{year}-{month:02d}"
    try:
        row = conn.execute(
            """SELECT SUM(energy_produced_kwh) AS actual FROM daily_production
               WHERE project_co = %s AND EXTRACT(YEAR FROM date) = %s AND EXTRACT(MONTH FROM date) = %s""",
            (project_co, year, month),
        ).fetchone()
        actual = float(row["actual"] or 0) if row else 0
        site = conn.execute(
            "SELECT annual_p50_kwh FROM site_registry WHERE project_co = %s LIMIT 1", (project_co,)
        ).fetchone()
        expected = (float(site["annual_p50_kwh"] or 0) / 12.0) if site else 0
        result = compute_pr(actual, expected)
        result["project_co"] = project_co
        result["period"] = period
        return result
    except Exception as e:
        return {"project_co": project_co, "period": period, "pr_pct": 0, "yield_gap_pct": 0, "error": str(e)}
