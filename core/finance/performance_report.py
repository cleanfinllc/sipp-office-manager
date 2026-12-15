"""
Performance reporting engine (Phase 9, updated Phase 15).

Expected-vs-actual production and PPA production-guarantee compliance —
the two analytical sections of the bank-targeted lender pack and the
Performance tab's 12-month view.

Expected kWh comes from om.performance_baseline (monthly P50/P90 per site,
seeded by scripts/sync_finance_terms.py — config P50s or a derived flat-CF
model). Actual kWh comes from ar.ppa_invoices.kwh_usage (billing-grade) for
PPA entities; for offset (behind-the-meter / ownership) entities, actual kWh
comes from om.performance_kpi_daily (telemetry) since offset entities have
no PPA invoices. Each row includes an actual_basis field: "billing" or
"telemetry".
"""
from __future__ import annotations

import structlog
from datetime import date

from core.portfolio import is_offset_entity
from db.connection import get_connection

logger = structlog.get_logger(__name__)


def _month_iter(end: date, months: int):
    """Yield (year, month) for the trailing *months* ending at *end*'s month."""
    y, m = end.year, end.month
    out = []
    for _ in range(months):
        out.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return list(reversed(out))


def _gap_policy() -> str:
    """How a month with no invoice inside the guarantee window is treated.

    ``incomplete`` (default): the guarantee cannot be called compliant; ``zero``:
    the month counts as 0 kWh measured against its full target (use only where
    invoicing is known to issue a zero-kWh invoice for a dead month — whether it
    does is a business fact this code does not guess).
    Config: office-config.json -> performance_report.guarantee_gap_policy.
    """
    try:
        from core.config_loader import get_config
        pol = ((get_config("office-config") or {}).get("performance_report") or {}
               ).get("guarantee_gap_policy", "incomplete")
    except Exception:
        pol = "incomplete"
    return pol if pol in ("incomplete", "zero") else "incomplete"


def assess_guarantee_window(window, actual: dict, target_fn, start=None,
                            gap_policy: str = "incomplete") -> dict:
    """Measured vs target over ``window`` [(year, month), ...] for ONE guarantee.

    ``actual`` maps (y, m) -> billed kWh; ``target_fn(y, m)`` returns an object
    with ``.kwh`` and ``.basis``. A month with no invoice is skipped from BOTH
    sides only when it is not an interior gap. An interior gap is a window month
    on/after the guarantee ``start`` ((year, month) or None) that has no invoice
    while a LATER window month does — a site dead for two of twelve months used
    to read 100% compliant because those months vanished from both sides. The
    newest uninvoiced months (not billed yet) are not gaps.
    """
    data_months = [ym for ym in window if actual.get(ym) is not None]
    last = data_months[-1] if data_months else None
    measured = target = 0.0
    n = 0
    basis_counts: dict[str, int] = {}
    gaps: list[str] = []
    for ym in window:
        t_start_ok = start is None or ym >= tuple(start)
        act = actual.get(ym)
        if act is None:
            if last is not None and ym < last and t_start_ok:
                gaps.append(f"{ym[0]}-{ym[1]:02d}")
                if gap_policy == "zero":
                    t = target_fn(*ym)
                    target += t.kwh
                    basis_counts[t.basis] = basis_counts.get(t.basis, 0) + 1
                    n += 1
            continue
        t = target_fn(*ym)
        measured += act
        target += t.kwh
        n += 1
        basis_counts[t.basis] = basis_counts.get(t.basis, 0) + 1
    return {"measured": measured, "target": target, "months": n,
            "basis_counts": basis_counts, "gap_months": gaps,
            "gap_policy": gap_policy}


def guarantee_status(measured: float, target: float, months: int,
                     gap_months: list, gap_policy: str = "incomplete") -> str:
    """compliant | at_risk | breach | incomplete | no_data.

    Gaps under the default policy make a would-be compliant/at-risk result
    ``incomplete``; a shortfall already visible on the billed months stays a
    breach (the missing months can only make it worse).
    """
    if not months:
        return "no_data"
    pct = (measured / target * 100) if target else None
    if pct is not None and pct < 95:
        return "breach"
    if gap_months and gap_policy != "zero":
        return "incomplete"
    if pct is None:
        return "no_data"
    return "compliant" if pct >= 100 else "at_risk"


def guarantee_status_summary(guarantees: list[dict]) -> str:
    """One narrative line built from a status COUNTER — never "all compliant"
    unless every guarantee is."""
    if not guarantees:
        return "none configured"
    from collections import Counter
    c = Counter(g.get("status") for g in guarantees)
    order = ("breach", "incomplete", "at_risk", "no_data", "compliant")
    parts = [f"{c[k]} {k.replace('_', ' ')}" for k in order if c.get(k)]
    for k in sorted(set(c) - set(order)):
        parts.append(f"{c[k]} {k}")
    line = f"{len(guarantees)} guarantees tracked: " + ", ".join(parts)
    if c.get("compliant") == len(guarantees):
        line += " (all compliant)"
    breached = [g["project_co"] for g in guarantees if g.get("status") == "breach"]
    if breached:
        line += f"; BREACH at: {', '.join(breached)}"
    return line


def expected_vs_actual(project_cos: list[str] | None = None,
                       months: int = 12,
                       end: date | None = None) -> dict:
    """Trailing expected-vs-actual production per LLC per month.

    Returns {rows: [{project_co, year, month, expected_kwh, actual_kwh,
    variance_kwh, variance_pct}], totals: {project_co: {...}},
    portfolio: {...}} — actual_kwh None when no invoice exists for the month.
    """
    end = end or date.today()
    window = _month_iter(end, months)

    # expected: weather-adjusted (PowerTrack PV model, per actual month) is the
    # primary basis; static P50 baseline only fills months without WA data
    with get_connection("om") as conn:
        q = ("SELECT s.project_co, b.month, b.p50_kwh, b.p90_kwh "
             "FROM performance_baseline b JOIN site_registry s ON s.site_id = b.site_id")
        params: tuple = ()
        if project_cos is not None:
            q += " WHERE s.project_co = ANY(%s)"
            params = (list(project_cos),)
        base_rows = conn.execute(q, params).fetchall()
        qw = "SELECT project_co, year, month, wa_expected_kwh FROM weather_adjusted_baseline"
        if project_cos is not None:
            qw += " WHERE project_co = ANY(%s)"
        wa_rows = conn.execute(qw, params).fetchall()
    expected = {(r["project_co"], r["month"]): (r["p50_kwh"], r["p90_kwh"])
                for r in base_rows}
    wa = {(r["project_co"], r["year"], r["month"]): float(r["wa_expected_kwh"])
          for r in wa_rows}

    # actual: billed kWh by (llc, year, month) — PPA entities only
    with get_connection("ar") as conn:
        q = ("SELECT project_co, invoice_year, invoice_month, SUM(kwh_usage) AS kwh "
             "FROM ppa_invoices")
        params = ()
        if project_cos is not None:
            q += " WHERE project_co = ANY(%s)"
            params = (list(project_cos),)
        q += " GROUP BY project_co, invoice_year, invoice_month"
        act_rows = conn.execute(q, params).fetchall()
    actual = {(r["project_co"], r["invoice_year"], r["invoice_month"]): float(r["kwh"] or 0)
              for r in act_rows}
    actual_basis: dict[str, str] = {}  # llc → "billing"

    # actual: telemetry kWh by (llc, year, month) — offset entities only
    # Offset entities have no PPA invoices; source from performance_kpi_daily
    # Discover offset LLCs from site_registry (they may lack baseline/invoice rows)
    all_known_llcs = {k[0] for k in expected} | {k[0] for k in actual}
    offset_llcs = {llc for llc in all_known_llcs if is_offset_entity(llc)}
    if not offset_llcs or any(is_offset_entity(l) for l in (project_cos or [])):
        with get_connection("om") as conn:
            qr = "SELECT DISTINCT project_co FROM site_registry"
            rp: tuple = ()
            if project_cos is not None:
                qr += " WHERE project_co = ANY(%s)"
                rp = (list(project_cos),)
            for r in conn.execute(qr, rp).fetchall():
                if is_offset_entity(r["project_co"]):
                    offset_llcs.add(r["project_co"])
    if offset_llcs:
        with get_connection("om") as conn:
            q = ("SELECT s.project_co, EXTRACT(YEAR FROM p.report_date)::int AS yr, "
                 "EXTRACT(MONTH FROM p.report_date)::int AS mo, "
                 "SUM(p.actual_kwh) AS kwh "
                 "FROM performance_kpi_daily p "
                 "JOIN site_registry s ON s.site_id = p.site_id "
                 "WHERE s.project_co = ANY(%s) "
                 "GROUP BY s.project_co, yr, mo")
            tele_rows = conn.execute(q, (list(offset_llcs),)).fetchall()
        for r in tele_rows:
            key = (r["project_co"], int(r["yr"]), int(r["mo"]))
            actual[key] = float(r["kwh"] or 0)
            actual_basis[r["project_co"]] = "telemetry"

    llcs = sorted({k[0] for k in expected} | {k[0] for k in actual} | offset_llcs)
    if project_cos is not None:
        llcs = [l for l in llcs if l in set(project_cos)]

    rows, totals = [], {}
    for llc in llcs:
        t_exp = t_act = 0.0
        n_act = n_wa = 0
        for (y, m) in window:
            wa_val = wa.get((llc, y, m))
            basis = "weather_adjusted" if wa_val is not None else "p50"
            exp = wa_val if wa_val is not None else expected.get((llc, m), (None, None))[0]
            act = actual.get((llc, y, m))
            var = (act - exp) if (act is not None and exp) else None
            act_basis = actual_basis.get(llc, "billing") if act is not None else None
            rows.append({
                "project_co": llc, "year": y, "month": m,
                "expected_kwh": exp, "expected_basis": basis, "actual_kwh": act,
                "actual_basis": act_basis,
                "variance_kwh": round(var, 1) if var is not None else None,
                "variance_pct": round(var / exp * 100, 1) if (var is not None and exp) else None,
            })
            # totals compare matched months only — summing expected for months
            # that have no billed actual yet (e.g. the current month) would
            # overstate the shortfall
            if act is not None:
                t_act += act
                n_act += 1
                if exp:
                    t_exp += exp
                    if wa_val is not None:
                        n_wa += 1
        totals[llc] = {
            "expected_kwh": round(t_exp),
            "actual_kwh": round(t_act),
            "months_with_actuals": n_act,
            "wa_months": n_wa,
            "variance_pct": round((t_act - t_exp) / t_exp * 100, 1) if t_exp else None,
        }

    p_exp = sum(t["expected_kwh"] for t in totals.values())
    p_act = sum(t["actual_kwh"] for t in totals.values())
    return {
        "window": [{"year": y, "month": m} for (y, m) in window],
        "rows": rows,
        "totals": totals,
        "portfolio": {
            "expected_kwh": p_exp, "actual_kwh": p_act,
            "variance_pct": round((p_act - p_exp) / p_exp * 100, 1) if p_exp else None,
            "wa_months": sum(t["wa_months"] for t in totals.values()),
            "total_months": sum(t["months_with_actuals"] for t in totals.values()),
        },
    }


def guarantee_compliance(project_cos: list[str] | None = None,
                         end: date | None = None) -> list[dict]:
    """PPA production-guarantee status per guarantee.

    The compliance target is computed by the guarantee's named *model*
    (core/finance/guarantee_models.py). For 'meor_weather_adjusted'
    ("MEOR-Guarantee"): target_month = weather-adjusted expected kWh
    (om.weather_adjusted_baseline, PowerTrack PV model) x guarantee_rate,
    falling back to the contract-year schedule (om.guarantee_schedule)
    for months without WA data. Only months with billed actuals count on
    both sides. Status: compliant / at_risk (≥95%) / breach (<95%).
    """
    import json as _json

    from core.finance.guarantee_models import GuaranteeContext, get_model

    end = end or date.today()
    with get_connection("om") as conn:
        q = "SELECT * FROM ppa_production_guarantees"
        params: tuple = ()
        if project_cos is not None:
            q += " WHERE project_co = ANY(%s)"
            params = (list(project_cos),)
        guarantees = [dict(r) for r in conn.execute(q, params).fetchall()]
        if not guarantees:
            return []
        gids = [g["guarantee_id"] for g in guarantees]
        schedules: dict[int, dict[int, float]] = {}
        for r in conn.execute(
                "SELECT guarantee_id, contract_year, guaranteed_kwh "
                "FROM guarantee_schedule WHERE guarantee_id = ANY(%s)", (gids,)).fetchall():
            schedules.setdefault(r["guarantee_id"], {})[r["contract_year"]] = \
                float(r["guaranteed_kwh"])
        wa: dict[str, dict[tuple[int, int], float]] = {}
        for r in conn.execute(
                "SELECT project_co, year, month, wa_expected_kwh "
                "FROM weather_adjusted_baseline").fetchall():
            wa.setdefault(r["project_co"], {})[(r["year"], r["month"])] = \
                float(r["wa_expected_kwh"])

    with get_connection("ar") as conn:
        rows = conn.execute(
            "SELECT project_co, invoice_year, invoice_month, SUM(kwh_usage) AS kwh "
            "FROM ppa_invoices GROUP BY 1, 2, 3").fetchall()
    actual = {}
    for r in rows:
        if r["kwh"] is None:
            continue   # an invoice with no kWh is unknown, not 0 kWh
        actual.setdefault(r["project_co"], {})[(r["invoice_year"], r["invoice_month"])] = \
            float(r["kwh"])

    out = []
    for g in guarantees:
        llc = g["project_co"]
        model = get_model(g.get("guarantee_model"))
        params = g.get("model_params") or {}
        if isinstance(params, str):
            try:
                params = _json.loads(params)
            except ValueError:
                params = {}
        start = g.get("start_date")
        ctx = GuaranteeContext(
            guarantee=g, params=params,
            year_schedule=schedules.get(g["guarantee_id"], {}),
            wa_baseline=wa.get(llc, {}),
            start_year=start.year if start else None,
            start_month=start.month if start else None)

        if g.get("measurement") == "calendar_year":
            window = [(end.year, m) for m in range(1, end.month + 1)]
        else:  # rolling_12mo
            window = _month_iter(end, 12)

        policy = _gap_policy()
        gstart = (start.year, start.month) if start else None
        a = assess_guarantee_window(
            window, actual.get(llc, {}),
            lambda y, m: model.monthly_target(ctx, y, m),
            start=gstart, gap_policy=policy)
        measured, target = a["measured"], a["target"]
        months_with_data, basis_counts = a["months"], a["basis_counts"]

        wa_months = basis_counts.get("weather_adjusted", 0)
        target_basis = ("weather_adjusted" if wa_months == months_with_data and wa_months
                        else "mixed" if wa_months
                        else "schedule" if basis_counts.get("schedule")
                        else "static")
        shortfall = max(target - measured, 0)
        pct = (measured / target * 100) if target else None
        status = guarantee_status(measured, target, months_with_data,
                                  a["gap_months"], policy)
        out.append({
            "project_co": llc,
            "guarantee_type": g["guarantee_type"],
            "guarantee_model": model.name,
            "guarantee_model_display": model.display_name,
            "guarantee_rate": params.get("guarantee_rate"),
            "guaranteed_value": g["guaranteed_value"],
            "measurement": g["measurement"],
            "basis": g.get("basis"),
            "target_basis": target_basis,
            "wa_months": wa_months,
            "months_measured": months_with_data,
            "measured_kwh": round(measured),
            "target_kwh": round(target),
            "attainment_pct": round(pct, 1) if pct is not None else None,
            "shortfall_kwh": round(shortfall),
            "est_damages_usd": round(shortfall * (g.get("shortfall_rate") or 0), 2),
            "status": status,
            "gap_months": a["gap_months"],
            "gap_policy": policy,
        })
    return out
