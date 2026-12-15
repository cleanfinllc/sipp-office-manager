"""performance blueprint — routes extracted from dashboard/app.py."""
from flask import Blueprint
from core.auth import ACCESS_PORTFOLIO, require_role
from db.connection import get_connection
from flask import jsonify, request as flask_request
from dashboard.scope import _request_scope_llcs
from dashboard.state import (
    logger,
)

performance_bp = Blueprint("performance", __name__)

@performance_bp.route("/api/performance/expected-vs-actual")
@require_role("admin", "finance", "analyst", "field_ops", access=ACCESS_PORTFOLIO)
def api_perf_expected_vs_actual():
    """Trailing expected-vs-actual production (Phase 9)."""
    try:
        months = min(int(flask_request.args.get("months", 12)), 36)
        scope = _request_scope_llcs()
        from core.finance.performance_report import expected_vs_actual
        return jsonify(expected_vs_actual(
            project_cos=sorted(scope) if scope is not None else None, months=months))
    except Exception:
        logger.exception("expected-vs-actual failed")
        return jsonify({"rows": [], "totals": {}, "portfolio": {}})

#: Classic-PR tier below which a site counts as underperforming.
UNDERPERFORM_PR_PCT = 80.0
#: Trailing window, in days, for every figure on the Performance tab.
WINDOW_DAYS = 30


#: PR is actual ÷ expected energy, and only a project company LLC has an
#: expected-energy baseline. An entity of any other type has real kWh but no
#: baseline, so it can never have a PR: it is left out of the
#: PR tables rather than shown as a permanently empty row.
_PROJECT_COMPANIES_ONLY = " AND s.entity_type = 'spv'"


def is_underperformer(pr_pct, expected_pr_pct) -> bool:
    """The ONE rule for flagging a project company: its PR over the window is
    below the tier, or below its own expected PR for the month. The header
    count and the Underperformers list both use it. Unknown PR is not flagged."""
    if pr_pct is None:
        return False
    return pr_pct < UNDERPERFORM_PR_PCT or (
        expected_pr_pct is not None and pr_pct < expected_pr_pct)


@performance_bp.route("/api/performance/kpis", methods=["GET"])
@require_role("field_ops", "analyst", "admin", access=ACCESS_PORTFOLIO)
def api_performance_kpis():
    """Portfolio PR / availability KPIs from the two DAILY feeds.

    * ``performance_kpi_daily`` (scripts/populate_performance_kpi.py, daily) —
      per project company: performance ratio (actual / expected), measured
      availability.
    * ``cf_daily_summary`` (the O&M pipeline, daily) — per physical site:
      capacity factor. This is the site-level view; PR is not computed per
      physical site.

    Both cover the trailing ``WINDOW_DAYS`` and the response says how fresh each
    feed is (``as_of``), so an idle feed is visible on the page.

      {window_days, kpis: {total_sites, physical_sites, avg_pr_percent,
                           underperformers},
       as_of: {kpi, capacity_factor},
       site_performance: [{site_id, site_name, pr_percent,
                           availability_percent, days, status}],
       site_capacity_factors: [{site_name, project_co, avg_cf_pct, min_cf_pct,
                                days, last_date}]}
    """
    try:
        llcs = _request_scope_llcs()
        site = flask_request.args.get("site", "")
        with get_connection("om") as conn:
            q = ("SELECT k.site_id, "
                 "COALESCE(NULLIF(s.short_name, ''), s.project_co) AS site_name, "
                 "AVG(k.performance_ratio) AS avg_pr, "
                 "AVG(k.availability_pct) AS avg_avail, "
                 "COUNT(k.performance_ratio) AS days, MAX(k.report_date) AS last_date, "
                 "pb.expected_pr "
                 "FROM performance_kpi_daily k "
                 "JOIN site_registry s ON s.site_id = k.site_id "
                 "LEFT JOIN performance_baseline pb ON pb.site_id = k.site_id "
                 "     AND pb.month = EXTRACT(MONTH FROM CURRENT_DATE) "
                 "WHERE k.report_date >= CURRENT_DATE - make_interval(days => ?) "
                 + _PROJECT_COMPANIES_ONLY)
            params = [WINDOW_DAYS]
            if site:
                q += " AND k.site_id = ?"
                params.append(int(site))
            if llcs is not None:
                q += " AND s.project_co = ANY(?)"
                params.append(list(llcs))
            q += " GROUP BY k.site_id, site_name, pb.expected_pr ORDER BY avg_pr ASC NULLS LAST"
            rows = [dict(r) for r in conn.execute(q, params).fetchall()]
            cf_rows = site_capacity_factors(conn, llcs)

        site_performance = []
        pr_values = []
        underperformers = 0
        for r in rows:
            pr_pct = round(r["avg_pr"] * 100, 1) if r["avg_pr"] is not None else None
            avail = round(r["avg_avail"], 1) if r["avg_avail"] is not None else None
            exp_pct = (round(r["expected_pr"] * 100, 1)
                       if r.get("expected_pr") is not None else None)
            if pr_pct is not None:
                pr_values.append(pr_pct)
                if is_underperformer(pr_pct, exp_pct):
                    underperformers += 1
                    status = ("Below %d%%" % UNDERPERFORM_PR_PCT
                              if pr_pct < UNDERPERFORM_PR_PCT else "Below expected")
                else:
                    status = "OK"
            else:
                status = "No data"
            site_performance.append({
                "site_id": r["site_id"],
                "site_name": r["site_name"],
                "pr_percent": pr_pct,
                "expected_pr_percent": exp_pct,
                "availability_percent": avail,
                "days": r["days"],
                "status": status,
            })

        avg_pr_percent = round(sum(pr_values) / len(pr_values), 1) if pr_values else None
        kpi_dates = [r["last_date"] for r in rows if r.get("last_date")]
        cf_dates = [r["last_date"] for r in cf_rows if r.get("last_date")]
        return jsonify({
            "window_days": WINDOW_DAYS,
            "threshold_pr_percent": UNDERPERFORM_PR_PCT,
            # False while no company has an expected PR for this month: the
            # page then states the 80% tier alone, not a rule that cannot fire.
            "expected_pr_set": any(
                r["expected_pr_percent"] is not None for r in site_performance),
            "kpis": {
                "total_sites": len(site_performance),
                "physical_sites": len(cf_rows),
                "avg_pr_percent": avg_pr_percent,
                "underperformers": underperformers,
            },
            "as_of": {"kpi": str(max(kpi_dates))[:10] if kpi_dates else None,
                      "capacity_factor": max(cf_dates) if cf_dates else None},
            "site_performance": site_performance,
            "site_capacity_factors": cf_rows,
        })
    except Exception:
        logger.exception("performance kpis failed")
        return jsonify({"kpis": {}, "site_performance": [], "site_capacity_factors": []})


#: SQL expression folding en/em dashes to a hyphen (see site_capacity_factors).
_DASHLESS = "translate({}, '\u2013\u2014', '--')"


def site_capacity_factors(conn, llcs=None, days: int | None = None) -> list[dict]:
    """Trailing average capacity factor per PHYSICAL site (cf_daily_summary).

    The site → project company mapping comes from inverter_registry (the feed
    itself is keyed on the monitoring site name), which is also what scopes the
    list for a portfolio-restricted user: a site with no mapping is shown only
    to an unrestricted one. ``report_date`` is TEXT in this table.

    Names are compared with en/em dashes folded to a hyphen: the monitoring
    portal renamed a site from "X - Y" to "X – Y" and the exact-match join
    dropped its project company.
    """
    rows = conn.execute(
        "SELECT MAX(c.ae_site_name) AS site_name, m.project_co, "
        "       AVG(c.avg_cf_pct) AS avg_cf, MIN(c.avg_cf_pct) AS min_cf, "
        "       COUNT(c.avg_cf_pct) AS days, MAX(c.report_date) AS last_date "
        "FROM cf_daily_summary c "
        "LEFT JOIN (SELECT DISTINCT " + _DASHLESS.format("ir.ae_site_name") + " AS name_key, "
        "                    s.project_co "
        "             FROM inverter_registry ir JOIN site_registry s ON s.site_id = ir.site_id) m "
        "       ON m.name_key = " + _DASHLESS.format("c.ae_site_name") + " "
        "WHERE c.report_date::date >= CURRENT_DATE - make_interval(days => ?) "
        "GROUP BY " + _DASHLESS.format("c.ae_site_name") + ", m.project_co "
        "ORDER BY avg_cf ASC NULLS LAST", [days or WINDOW_DAYS]).fetchall()
    out = []
    for r in rows:
        if llcs is not None and r["project_co"] not in llcs:
            continue
        out.append({
            "site_name": r["site_name"],
            "project_co": r["project_co"],
            "avg_cf_pct": round(float(r["avg_cf"]), 1) if r["avg_cf"] is not None else None,
            "min_cf_pct": round(float(r["min_cf"]), 1) if r["min_cf"] is not None else None,
            "days": r["days"],
            "last_date": str(r["last_date"])[:10] if r["last_date"] else None,
        })
    return out


@performance_bp.route("/api/performance/underperformers", methods=["GET"])
@require_role("field_ops", "analyst", "admin", access=ACCESS_PORTFOLIO)
def api_performance_underperformers():
    """Wrapped contract for loadPerfUnder (dashboard.html expects d.sites).

    Frontend reads: site_name, pr_percent, expected_pr_percent. avg_pr is an
    AVG of performance_ratio (0-1) from performance_kpi_daily, scaled ×100 to
    percent; expected_pr_percent comes from the current-month row of
    performance_baseline (expected_pr, also 0-1, scaled ×100). site_name =
    COALESCE(short_name, project_co) per the kpis endpoint convention.
    """
    try:
        with get_connection("om") as conn:
            q = ("""
                SELECT k.site_id,
                       COALESCE(NULLIF(s.short_name, ''), s.project_co) AS site_name,
                       SUM(k.yield_gap_kwh) AS yield_gap_kwh,
                       SUM(k.yield_gap_usd) AS yield_gap_usd,
                       AVG(k.performance_ratio) AS avg_pr,
                       AVG(k.availability_pct) AS avg_availability,
                       pb.expected_pr
                FROM performance_kpi_daily k
                JOIN site_registry s ON s.site_id = k.site_id
                LEFT JOIN performance_baseline pb
                       ON pb.site_id = k.site_id
                      AND pb.month = EXTRACT(MONTH FROM CURRENT_DATE)
                WHERE k.report_date >= CURRENT_DATE - make_interval(days => ?)
                """ + _PROJECT_COMPANIES_ONLY)
            params = [30]
            llcs = _request_scope_llcs()
            if llcs is not None:
                q += " AND s.project_co = ANY(?)"
                params.append(list(llcs))
            q += (" GROUP BY k.site_id, site_name, pb.expected_pr "
                  "ORDER BY SUM(k.yield_gap_usd) DESC NULLS LAST LIMIT 25")
            rows = conn.execute(q, params).fetchall()
            sites = []
            for r in rows:
                pr_pct = round(r["avg_pr"] * 100, 1) if r["avg_pr"] is not None else None
                exp_pct = round(r["expected_pr"] * 100, 1) if r["expected_pr"] is not None else None
                # Only sites that ARE underperforming: below the 80% tier, or
                # below their own expected PR. The list used to return every
                # site, so 101-107% PR rows were painted red (2026-11-13).
                if not is_underperformer(pr_pct, exp_pct):
                    continue
                sites.append({
                    "site_name": r["site_name"],
                    "pr_percent": pr_pct,
                    "expected_pr_percent": exp_pct,
                    "yield_gap_kwh": r["yield_gap_kwh"],
                })
            return jsonify({"sites": sites, "window_days": 30,
                            "threshold_pr_percent": UNDERPERFORM_PR_PCT})
    except Exception:
        logger.exception("performance underperformers failed")
        return jsonify({"sites": []})
