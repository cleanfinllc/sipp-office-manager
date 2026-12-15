"""finance blueprint — routes extracted from dashboard/app.py."""
from flask import Blueprint
import json
import os
from core.auth import ACCESS_PORTFOLIO, require_role
from datetime import date, datetime
from db.connection import get_connection
from flask import jsonify, request as flask_request, send_file
from dashboard.scope import (
    _llc_in_scope,
    _llc_visible,
    _pf_filter,
    _portfolio_visible,
    _request_scope_llcs,
)
from dashboard.state import (
    logger,
    request,
)

finance_bp = Blueprint("finance", __name__)

# An invoice is settled once a deposit has been applied to it. 'matched' is only
# the 1:1 case; 'consolidated' (1 deposit -> N invoices), 'split' (N -> 1) and
# 'manual' (hand-entered reconciliation) count as paid too. Omitting them
# understated collections and the collection rate.
_SETTLED = ("matched", "consolidated", "split", "manual")

@finance_bp.route("/api/terms/<path:llc>")
@require_role("admin", "finance", "analyst", access=ACCESS_PORTFOLIO)
def api_asset_terms(llc: str):
    """Aggregated PPA / site-lease / financing terms for one LLC."""
    scope = _request_scope_llcs()
    if scope is not None and llc not in scope:
        return jsonify({"error": "Forbidden — LLC not permitted"}), 403
    out = {"project_co": llc, "ppa": None, "site_lease": None,
           "revenue_model": "ppa", "ownership": None,
           "financing": {"structure": None, "sale_leaseback": None,
                          "tax_equity": None, "debt": []}}
    try:
        from core.config_loader import get_config
        ents = get_config("entities").get("entities", [])
        ent = next((e for e in ents
                    if e.get("legal_name") == llc), {})
        out["financing"]["structure"] = ent.get("payment_type")
        out["revenue_model"] = ent.get("revenue_model", "ppa")
        if out["revenue_model"] == "offset":
            out["ownership"] = {
                "model": "Owned outright — power offset",
                "offset_value_per_kwh": ent.get("offset_value_per_kwh"),
                "note": "No PPA, no invoices by design; energy value = avoided retail rate"
                        + ("" if ent.get("offset_value_per_kwh") else " (not yet provided)"),
            }
    except Exception:
        pass
    try:
        with get_connection("office_manager") as conn:
            for r in conn.execute(
                    "SELECT * FROM contracts WHERE project_co = %s", (llc,)).fetchall():
                d = dict(r)
                for k in ("key_dates", "terms"):
                    if isinstance(d.get(k), str):
                        try:
                            d[k] = json.loads(d[k])
                        except Exception:
                            pass
                if d["contract_type"] == "ppa":
                    out["ppa"] = d
                elif d["contract_type"] == "land_lease":
                    out["site_lease"] = d
        with get_connection("om") as conn:
            g = conn.execute(
                "SELECT * FROM ppa_production_guarantees WHERE project_co = %s",
                (llc,)).fetchone()
            if g and out["ppa"]:
                out["ppa"]["guarantee"] = dict(g)
        with get_connection("finance") as conn:
            slb = conn.execute(
                "SELECT * FROM sale_leasebacks WHERE project_co = %s", (llc,)).fetchone()
            if slb:
                out["financing"]["sale_leaseback"] = dict(slb)
            te = conn.execute(
                "SELECT * FROM tax_equity_partnerships WHERE project_co = %s",
                (llc,)).fetchone()
            if te:
                out["financing"]["tax_equity"] = dict(te)
            out["financing"]["debt"] = [dict(r) for r in conn.execute(
                "SELECT * FROM debt_instruments WHERE project_co = %s", (llc,)).fetchall()]
        return jsonify(out)
    except Exception:
        logger.exception("asset terms failed")
        return jsonify({"error": "Internal server error"}), 500

@finance_bp.route("/api/finance/guarantees")
@require_role("admin", "finance", "analyst", access=ACCESS_PORTFOLIO)
def api_finance_guarantees():
    """PPA production-guarantee compliance (Phase 9)."""
    try:
        scope = _request_scope_llcs()
        from core.finance.performance_report import guarantee_compliance
        return jsonify(guarantee_compliance(
            project_cos=sorted(scope) if scope is not None else None))
    except Exception:
        logger.exception("guarantee compliance failed")
        return jsonify([])

@finance_bp.route("/api/finance/report-packs/<int:pid>/download")
@require_role("admin", "finance")
def api_report_pack_download(pid: int):
    """Stream a generated lender pack.

    The pack is built by the lender_packager JOB, whose local ``output/`` is
    another container's ephemeral disk — the dashboard could never read it, so
    every download answered 404 in production (found 2026-11-13). The job also
    uploads both files to the file store under ``lender_reports/``; that copy is
    what is served. A local file under ``output/`` is still used when present
    (local deployments). The 404 says which lookup failed.
    """
    import io
    try:
        with get_connection("office_manager") as conn:
            row = conn.execute(
                "SELECT file_path, project_co FROM report_packs WHERE id = %s",
                (pid,)).fetchone()
        # report_packs.project_co holds the PORTFOLIO the pack was built for.
        if not row or not row["file_path"] or not _portfolio_visible(row["project_co"]):
            return jsonify({"error": "not found"}), 404
        data, name, why = load_report_pack(row["file_path"])
        if data is None:
            logger.warning("report pack %s unavailable: %s", pid, why)
            return jsonify({"error": f"file unavailable: {why}"}), 404
        return send_file(io.BytesIO(data), as_attachment=True, download_name=name)
    except Exception:
        logger.exception("report pack download failed")
        return jsonify({"error": "Internal server error"}), 500


def _days_old(value) -> int | None:
    """Whole days from a date/datetime/ISO string to today; None when unknown."""
    if not value:
        return None
    try:
        d = value if isinstance(value, date) and not isinstance(value, datetime) \
            else datetime.fromisoformat(str(value).replace(" ", "T")[:19]).date()
        return (date.today() - d).days
    except (TypeError, ValueError):
        return None


def load_report_pack(file_path: str, store=None):
    """``(bytes, filename, reason)`` for a report_packs.file_path.

    Order: a real file under the local ``output/`` root (path-traversal-safe),
    then the file store at ``lender_reports/<name>``. Rows written before
    2026-11-13 hold either a store-relative path (xlsx) or the job container's
    absolute path (pdf); both resolve by file NAME in the store.
    """
    name = os.path.basename(str(file_path).replace("\\", "/"))
    if not name or name in (".", ".."):
        return None, name, "invalid file name"
    root = os.path.realpath(os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "output"))
    local = os.path.realpath(file_path if os.path.isabs(str(file_path))
                             else os.path.join(root, str(file_path)))
    if local.startswith(root + os.sep) and os.path.isfile(local):
        with open(local, "rb") as f:
            return f.read(), name, ""
    try:
        if store is None:
            from core.providers.storage.factory import get_configured_store
            store = get_configured_store()
        return store.read_bytes(f"lender_reports/{name}"), name, ""
    except Exception as exc:  # noqa: BLE001 - reported to the caller as the reason
        return None, name, f"not on local disk and not in the file store ({type(exc).__name__})"

def _deposit_coverage() -> dict:
    """Latest bank-statement month ingested per entity, and the oldest of them."""
    try:
        with get_connection("ar") as conn:
            rows = conn.execute(
                "SELECT entity, MAX(statement_year * 100 + statement_month) AS latest "
                "FROM bank_deposits GROUP BY entity").fetchall()
    except Exception:
        logger.exception("deposit coverage lookup failed")
        return {"by_entity": {}, "oldest": None, "known": False}
    by_entity = {}
    for r in rows:
        if r["latest"]:
            y, m = divmod(int(r["latest"]), 100)
            by_entity[r["entity"]] = f"{y:04d}-{m:02d}"
    return {"by_entity": by_entity,
            "oldest": min(by_entity.values()) if by_entity else None,
            "known": True}


@finance_bp.route("/api/ar/aging")
@require_role("admin", "finance", "analyst", access=ACCESS_PORTFOLIO)
def api_ar_aging():
    """Return AR reconciliation data for the last 3 months: KPIs, aging buckets, per-LLC summary, invoice detail."""
    import calendar as _cal
    try:
        today = datetime.now().date()
        # 3-month rolling window: (year*12+month) >= today's ordinal minus 3
        cutoff_ordinal = today.year * 12 + today.month - 3

        with get_connection("ar") as conn:
            rows = conn.execute("""
                SELECT
                    i.id            AS invoice_id,
                    i.project_co,
                    i.customer,
                    i.invoice_month,
                    i.invoice_year,
                    i.total_amount  AS invoice_amount,
                    i.kwh_usage,
                    i.effective_rate,
                    m.match_status,
                    m.amount_delta,
                    m.days_to_payment,
                    m.notes         AS match_notes,
                    d.txn_date      AS payment_date,
                    d.description   AS payment_desc,
                    d.amount        AS payment_amount,
                    d.bank,
                    d.account_number,
                    -- Cash applied to THIS invoice. payment_amount is the whole
                    -- deposit, so summing it double-counts a consolidated payment
                    -- (1 deposit -> N invoices) and undercounts a split (N -> 1).
                    (SELECT COALESCE(SUM(l.allocation_amount), 0)
                       FROM deposit_invoice_links l
                      WHERE l.invoice_id = i.id) AS allocated_amount
                FROM ppa_invoices i
                LEFT JOIN ar_matches m ON m.invoice_id = i.id
                LEFT JOIN bank_deposits d ON d.id = m.deposit_id
                WHERE (i.invoice_year * 12 + i.invoice_month) >= ?
                ORDER BY i.project_co, i.invoice_year, i.invoice_month
            """, (cutoff_ordinal,)).fetchall()
        invoices = []
        for r in rows:
            r = dict(r)
            period_end = today.replace(
                year=r["invoice_year"], month=r["invoice_month"],
                day=_cal.monthrange(r["invoice_year"], r["invoice_month"])[1]
            )
            r["days_open"] = (today - period_end).days
            r["period"] = f"{r['invoice_month']:02d}/{r['invoice_year']}"
            invoices.append(r)

        invoices = _pf_filter(invoices)

        total_invoiced  = sum(r["invoice_amount"] or 0 for r in invoices)
        total_collected = sum(r["allocated_amount"] or 0 for r in invoices
                              if r["match_status"] in _SETTLED)
        open_ar         = sum(r["invoice_amount"] or 0 for r in invoices
                              if r["match_status"] == "unmatched")
        partial_ar      = sum(r["invoice_amount"] or 0 for r in invoices
                              if r["match_status"] == "partial")
        n_total     = len(invoices)
        n_matched   = sum(1 for r in invoices if r["match_status"] in _SETTLED)
        n_partial   = sum(1 for r in invoices if r["match_status"] == "partial")
        n_unmatched = sum(1 for r in invoices if r["match_status"] == "unmatched")
        collection_rate = round(n_matched / n_total * 100, 1) if n_total else 0

        buckets = {"0_15": {"count":0,"amount":0}, "16_30": {"count":0,"amount":0},
                   "31_60": {"count":0,"amount":0}, "60_plus": {"count":0,"amount":0}}
        for r in invoices:
            if r["match_status"] not in ("unmatched", "partial"):
                continue
            d_open = r["days_open"]
            amt = r["invoice_amount"] or 0
            key = "0_15" if d_open <= 15 else "16_30" if d_open <= 30 else "31_60" if d_open <= 60 else "60_plus"
            buckets[key]["count"] += 1
            buckets[key]["amount"] = round(buckets[key]["amount"] + amt, 2)

        llc_map = {}
        for r in invoices:
            llc = r["project_co"]
            if llc not in llc_map:
                llc_map[llc] = {"project_co": llc, "customer": r["customer"],
                                 "total":0, "matched":0, "partial":0, "unmatched":0,
                                 "total_invoiced":0.0, "collected":0.0, "open_ar":0.0,
                                 "collection_rate":0.0}
            g = llc_map[llc]
            g["total"] += 1
            amt = r["invoice_amount"] or 0
            g["total_invoiced"] = round(g["total_invoiced"] + amt, 2)
            if r["match_status"] in _SETTLED:
                g["matched"] += 1
                g["collected"] = round(g["collected"] + (r["allocated_amount"] or 0), 2)
            elif r["match_status"] == "partial":
                g["partial"] += 1
            elif r["match_status"] == "unmatched":
                g["unmatched"] += 1
                g["open_ar"] = round(g["open_ar"] + amt, 2)
            g["collection_rate"] = round(g["matched"] / g["total"] * 100, 1) if g["total"] else 0

        return jsonify({
            "kpis": {
                "total": n_total, "matched": n_matched, "partial": n_partial,
                "unmatched": n_unmatched,
                "total_invoiced": round(total_invoiced, 2),
                "total_collected": round(total_collected, 2),
                "open_ar": round(open_ar, 2),
                "partial_ar": round(partial_ar, 2),
                "collection_rate": collection_rate,
            },
            "aging": buckets,
            "llc_summary": list(llc_map.values()),
            "invoices": invoices,
            # "Unmatched" means "no deposit found in the statements ingested so
            # far". When statements stop months ago, an invoice that was paid
            # reads as open AR — the page must say how far the deposits go.
            "deposit_coverage": _deposit_coverage(),
        })
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@finance_bp.route("/api/cash/report")
@require_role("admin", "finance", "analyst")
def api_cash_report():
    """Return cash management data for a given month (default: latest)."""
    month = flask_request.args.get("month")
    try:
        with get_connection("office_manager") as conn:
            if not month:
                row = conn.execute(
                    "SELECT month FROM cash_payments ORDER BY month DESC LIMIT 1"
                ).fetchone()
                if not row:
                    # No cash data yet — keep the KPI shape stable so callers can
                    # read kpis.total_due etc. without undefined checks.
                    return jsonify({
                        "month": None, "rows": [], "months": [],
                        "kpis": {"total_due": 0, "total_available": 0, "net_surplus": 0,
                                 "n_shortfall": 0, "n_low_buffer": 0,
                                 "n_missing": 0, "n_ok": 0},
                    })
                month = row["month"]

            rows = conn.execute("""
                SELECT
                    p.project_co,
                    p.payment_type,
                    p.amount        AS payment_due,
                    p.payee,
                    p.due_day,
                    p.notes,
                    p.source        AS payment_source,
                    COALESCE(SUM(CASE WHEN b.account_type='control'
                                      THEN b.balance ELSE 0 END), 0)  AS control_balance,
                    COALESCE(SUM(CASE WHEN b.account_type='operating'
                                      THEN b.balance ELSE 0 END), 0)  AS operating_balance,
                    COALESCE(SUM(b.balance), 0)                        AS total_available,
                    MAX(b.bank_name)                                   AS bank_name,
                    MAX(b.fetch_method)                                AS fetch_method,
                    MAX(CAST(b.fetched_at AS TEXT))                    AS fetched_at
                FROM cash_payments p
                LEFT JOIN cash_balances b
                       ON b.month = p.month AND b.project_co = p.project_co
                WHERE p.month = ?
                GROUP BY p.project_co, p.payment_type, p.amount,
                         p.payee, p.due_day, p.notes, p.source
                ORDER BY p.project_co
            """, (month,)).fetchall()

            months_rows = conn.execute(
                "SELECT DISTINCT month FROM cash_payments ORDER BY month DESC"
            ).fetchall()

        if _request_scope_llcs() is not None:
            rows = [r for r in rows if _llc_visible(r["project_co"])]
        llc_rows = []
        for r in rows:
            r = dict(r)
            pd = r["payment_due"] or 0
            ta = r["total_available"] or 0
            sd = round(ta - pd, 2)
            r["surplus_deficit"] = sd
            if pd == 0:
                r["status"] = "AMOUNT MISSING"
            elif sd < 0:
                r["status"] = "SHORTFALL"
            elif sd < 0.10 * pd:
                r["status"] = "LOW BUFFER"
            else:
                r["status"] = "OK"
            llc_rows.append(r)

        total_due       = round(sum(r["payment_due"]     or 0 for r in llc_rows), 2)
        total_available = round(sum(r["total_available"] or 0 for r in llc_rows), 2)
        net_surplus     = round(total_available - total_due, 2)

        return jsonify({
            "month": month,
            "months": [r["month"] for r in months_rows],
            "kpis": {
                "total_due":       total_due,
                "total_available": total_available,
                "net_surplus":     net_surplus,
                "n_shortfall":     sum(1 for r in llc_rows if r["status"] == "SHORTFALL"),
                "n_low_buffer":    sum(1 for r in llc_rows if r["status"] == "LOW BUFFER"),
                "n_missing":       sum(1 for r in llc_rows if r["status"] == "AMOUNT MISSING"),
                "n_ok":            sum(1 for r in llc_rows if r["status"] == "OK"),
            },
            "rows": llc_rows,
        })
    except Exception:
        logger.exception("API error at %s", flask_request.path)
        return jsonify({"error": "Internal server error"}), 500

@finance_bp.route("/api/finance/debt")
@require_role("admin", "finance", access=ACCESS_PORTFOLIO)
def api_finance_debt():
    """List all debt instruments with latest balance."""
    try:
        with get_connection("finance") as conn:
            rows = conn.execute(
                # The balance is the latest schedule row ON OR BEFORE TODAY. It
                # used to take the last row of the schedule — the maturity
                # payment, whose ending balance is 0 — so a $2.5M loan showed
                # "$0 balance" (2026-11-13). Maturity falls back to the
                # schedule's last payment when the instrument does not carry one.
                "SELECT di.*, COALESCE(ds_bal.closing, di.principal) AS current_balance, "
                "ds_bal.as_of AS balance_as_of, ds_end.last_payment AS schedule_end "
                "FROM debt_instruments di LEFT JOIN LATERAL "
                "(SELECT ending_balance AS closing, payment_date AS as_of FROM debt_schedule "
                " WHERE instrument_id = di.id AND payment_date <= CURRENT_DATE "
                " ORDER BY payment_date DESC LIMIT 1) ds_bal ON TRUE "
                "LEFT JOIN LATERAL (SELECT MAX(payment_date) AS last_payment FROM debt_schedule "
                " WHERE instrument_id = di.id) ds_end ON TRUE ORDER BY di.project_co"
            ).fetchall()
            out = []
            for r in _pf_filter([dict(r) for r in rows]):
                if not r.get("maturity_date") and r.get("schedule_end"):
                    r["maturity_date"] = r["schedule_end"]
                for k in ("maturity_date", "balance_as_of", "schedule_end"):
                    if r.get(k) is not None:
                        r[k] = str(r[k])[:10]
                out.append(r)
            return jsonify(out)
    except Exception:
        logger.exception("finance debt list failed")
        return jsonify([])

@finance_bp.route("/api/finance/debt/<int:instrument_id>/schedule")
@require_role("admin", "finance")
def api_finance_debt_schedule(instrument_id):
    """Amortization schedule for one instrument."""
    try:
        with get_connection("finance") as conn:
            owner = conn.execute(
                "SELECT project_co FROM debt_instruments WHERE id = %s",
                (instrument_id,)).fetchone()
            if owner is None or not _llc_in_scope(owner["project_co"]):
                return jsonify([])
            rows = conn.execute(
                "SELECT * FROM debt_schedule WHERE instrument_id = %s ORDER BY period_no",
                (instrument_id,)
            ).fetchall()
            return jsonify([dict(r) for r in rows])
    except Exception:
        logger.exception("finance debt schedule failed")
        return jsonify([])

@finance_bp.route("/api/finance/dscr")
@require_role("admin", "finance", "analyst", access=ACCESS_PORTFOLIO)
def api_finance_dscr():
    """DSCR results — latest month per LLC."""
    try:
        with get_connection("finance") as conn:
            rows = conn.execute(
                "SELECT DISTINCT ON (project_co) * FROM dscr_results "
                "ORDER BY project_co, period_year DESC, period_month DESC"
            ).fetchall()
            return jsonify(_pf_filter([dict(r) for r in rows]))
    except Exception:
        logger.exception("finance dscr list failed")
        return jsonify([])

@finance_bp.route("/api/finance/tax-equity")
@require_role("admin", "finance", access=ACCESS_PORTFOLIO)
def api_finance_tax_equity():
    """Wrapped contract for loadFinTaxEquity (dashboard.html expects d.investments).

    Frontend reads: project_co, investor_name, structure_type, total_commitment,
    contributed_amount, status. tax_equity_partnerships stores
    investor_capital_commitment (aliased to total_commitment) and status; there
    is no contributed_amount column, so it is derived from the latest
    te_capital_accounts.capital_balance for the tax_equity partner.
    """
    try:
        with get_connection("finance") as conn:
            partnerships = conn.execute(
                "SELECT * FROM tax_equity_partnerships ORDER BY project_co"
            ).fetchall()
            raw = []
            for p in partnerships:
                pid = p["partnership_id"]
                allocs = conn.execute(
                    "SELECT * FROM te_allocations WHERE partnership_id = %s "
                    "ORDER BY period_year DESC, period_month DESC LIMIT 5",
                    (pid,)
                ).fetchall()
                accounts = conn.execute(
                    "SELECT * FROM te_capital_accounts WHERE partnership_id = %s ORDER BY as_of_date DESC LIMIT 2",
                    (pid,)
                ).fetchall()
                te_bal = conn.execute(
                    "SELECT capital_balance FROM te_capital_accounts "
                    "WHERE partnership_id = %s AND partner = 'tax_equity' "
                    "ORDER BY as_of_date DESC LIMIT 1",
                    (pid,)
                ).fetchone()
                d = dict(p)
                d["recent_allocations"] = [dict(a) for a in allocs]
                d["capital_accounts"] = [dict(a) for a in accounts]
                d["contributed_amount"] = te_bal["capital_balance"] if te_bal else None
                raw.append(d)
            investments = []
            for d in _pf_filter(raw):
                investments.append({
                    "project_co": d.get("project_co"),
                    "investor_name": d.get("investor_name"),
                    "structure_type": d.get("structure_type"),
                    "total_commitment": d.get("investor_capital_commitment"),
                    "contributed_amount": d.get("contributed_amount"),
                    "status": d.get("status"),
                })
            return jsonify({"investments": investments})
    except Exception:
        logger.exception("finance tax equity list failed")
        return jsonify({"investments": []})

@finance_bp.route("/api/finance/leases")
@require_role("admin", "finance", access=ACCESS_PORTFOLIO)
def api_finance_leases():
    """Sale-leaseback agreements with summary stats."""
    try:
        with get_connection("finance") as conn:
            rows = conn.execute(
                "SELECT slb.*, (SELECT COUNT(*) FROM slb_schedule WHERE slb_id = slb.slb_id) AS total_periods, "
                "(SELECT COUNT(*) FROM slb_schedule WHERE slb_id = slb.slb_id AND due_date < CURRENT_DATE) AS paid_periods "
                "FROM sale_leasebacks slb ORDER BY slb.project_co"
            ).fetchall()
            return jsonify(_pf_filter([dict(r) for r in rows]))
    except Exception:
        logger.exception("finance leases list failed")
        return jsonify([])

@finance_bp.route("/api/finance/reserves")
@require_role("admin", "finance", access=ACCESS_PORTFOLIO)
def api_finance_reserves():
    """Wrapped contract for loadFinReserves (dashboard.html expects d.reserves).

    Frontend reads: project_co, reserve_type, required_balance, current_balance,
    shortfall, status. reserve_accounts stores reserve_type / target_balance /
    current_balance; latest_balance comes from the latest reserve_balances row
    (lateral subquery, unchanged); status is derived from shortfall.

    A NULL target_balance means no requirement is configured for this reserve —
    Postgres's GREATEST() ignores the NULL and returns 0 for `shortfall`, which
    would otherwise read as "fully funded". An unset requirement is UNKNOWN, not
    OK — same principle as an unreadable Plaid balance (see reserves.py).
    """
    try:
        with get_connection("finance") as conn:
            rows = conn.execute(
                "SELECT ra.*, "
                "COALESCE(rb.balance, ra.current_balance) AS latest_balance, "
                "rb.as_of_date AS balance_as_of, "
                "GREATEST(ra.target_balance - COALESCE(rb.balance, ra.current_balance), 0) AS shortfall "
                "FROM reserve_accounts ra "
                "LEFT JOIN LATERAL (SELECT balance, as_of_date FROM reserve_balances "
                "WHERE reserve_id = ra.id ORDER BY as_of_date DESC LIMIT 1) rb ON TRUE "
                "ORDER BY ra.project_co"
            ).fetchall()
            reserves = []
            for r in _pf_filter([dict(r) for r in rows]):
                target = r.get("target_balance")
                sh = r.get("shortfall") or 0
                if target is None:
                    status = "UNKNOWN"
                elif sh > 0:
                    status = "SHORTFALL"
                else:
                    status = "OK"
                reserves.append({
                    "project_co": r.get("project_co"),
                    "reserve_type": r.get("reserve_type"),
                    "required_balance": target,
                    "current_balance": r.get("latest_balance"),
                    "shortfall": sh,
                    "status": status,
                    # A balance is a measurement with a date; without it a
                    # five-month-old figure reads as today's (2026-11-13).
                    "as_of": str(r["balance_as_of"])[:10] if r.get("balance_as_of") else None,
                    "age_days": _days_old(r.get("balance_as_of")),
                })
            return jsonify({"reserves": reserves})
    except Exception:
        logger.exception("finance reserves list failed")
        return jsonify({"reserves": []})

@finance_bp.route("/api/finance/covenants")
@require_role("admin", "finance")
def api_finance_covenants():
    """Covenant definitions and latest test results."""
    try:
        with get_connection("finance") as conn:
            covenants = [dict(c) for c in conn.execute(
                "SELECT c.*, COALESCE(c.project_co, d.project_co) AS owner_co "
                "FROM covenants c LEFT JOIN debt_instruments d ON d.id = c.instrument_id "
                "ORDER BY c.project_co, c.metric").fetchall()]
            covenants = _pf_filter(covenants, key="owner_co")
            for c in covenants:
                c.pop("owner_co", None)
            return jsonify(covenants)
    except Exception:
        logger.exception("finance covenants list failed")
        return jsonify([])

@finance_bp.route("/api/billing/rates", methods=["GET"])
@require_role("finance", "admin", "analyst", access=ACCESS_PORTFOLIO)
def api_billing_rates():
    """Wrapped contract for loadBillingRatesTab (dashboard.html expects d.rates).

    Frontend reads: project_co, customer_name, rate_usd_kwh, effective_date,
    status. ppa_rate_schedule stores base_rate_per_kwh; there is no customer
    column (customer_name renders as '—'). status is derived from
    effective_date (future-dated = Upcoming, else Active).
    """
    from datetime import date
    conn = get_connection("om")
    try:
        rows = conn.execute(
            "SELECT * FROM ppa_rate_schedule ORDER BY project_co, effective_date"
        ).fetchall()
        today = date.today()
        customers = {c["project_co"]: c["customer"] for c in conn.execute(
            "SELECT project_co, customer FROM site_registry").fetchall()}
        rates = []
        for r in _pf_filter([dict(r) for r in rows]):
            eff = r.get("effective_date")
            status = "Upcoming" if eff and eff > today else "Active"
            rates.append({
                "project_co": r.get("project_co"),
                "customer_name": customers.get(r.get("project_co")) or None,
                "rate_usd_kwh": r.get("base_rate_per_kwh"),
                "effective_date": str(eff) if eff else None,
                "status": status,
            })
        return jsonify({"rates": rates})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/billing/rates", methods=["POST"])
@require_role("finance", "admin")
def api_billing_rates_post():
    data = request.get_json(force=True)
    # a write naming an entity is a write to that entity's portfolio
    if not _llc_in_scope(data.get("project_co")):
        return jsonify({"error": "unknown project company"}), 404
    conn = get_connection("om")
    try:
        conn.execute(
            """INSERT INTO ppa_rate_schedule (project_co, effective_date, structure, base_rate_per_kwh,
               escalator_pct, escalator_anniversary, tou_periods, tiers, demand_charge_per_kw,
               floor_rate, ceiling_rate, notes)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (data.get("project_co"), data.get("effective_date"), data.get("structure", "flat"),
             data.get("base_rate_per_kwh", 0), data.get("escalator_pct", 0),
             data.get("escalator_anniversary"), json.dumps(data.get("tou_periods")),
             json.dumps(data.get("tiers")), data.get("demand_charge_per_kw", 0),
             data.get("floor_rate"), data.get("ceiling_rate"), data.get("notes"))
        )
        # Without this commit, close() -> pool.putconn() rolls the write
        # back and the change is silently discarded.
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/billing/adjustments", methods=["GET"])
@require_role("finance", "admin", access=ACCESS_PORTFOLIO)
def api_billing_adjustments():
    """Wrapped contract for loadBillingAdj (dashboard.html expects d.adjustments).

    Frontend reads: project_co, adjustment_type, amount_usd, billing_period,
    status. billing_adjustments stores adj_type / period / approved.
    """
    llc = request.args.get("llc", "")
    period = request.args.get("period", "")
    conn = get_connection("om")
    try:
        q = "SELECT * FROM billing_adjustments WHERE 1=1"
        params = []
        if llc:
            q += " AND project_co = %s"
            params.append(llc)
        if period:
            q += " AND period = %s"
            params.append(period)
        q += " ORDER BY created_at DESC"
        rows = conn.execute(q, params).fetchall()
        adjustments = []
        for r in _pf_filter([dict(r) for r in rows]):
            adjustments.append({
                "project_co": r.get("project_co"),
                "adjustment_type": r.get("adj_type"),
                "amount_usd": r.get("amount_usd"),
                "billing_period": r.get("period"),
                "status": "Approved" if r.get("approved") else "Pending",
            })
        return jsonify({"adjustments": adjustments})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/billing/curtailment", methods=["GET"])
@require_role("finance", "admin", "analyst")
def api_billing_curtailment():
    """D2: Return curtailment events from om_db."""
    llc = request.args.get("llc", "")
    conn = get_connection("om")
    try:
        if llc:
            rows = conn.execute(
                """SELECT ce.*, sr.short_name FROM curtailment_events ce
                   LEFT JOIN site_registry sr ON ce.site_id = sr.site_id
                   WHERE ce.project_co = %s ORDER BY ce.start_ts DESC LIMIT 100""",
                (llc,)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT ce.*, sr.short_name FROM curtailment_events ce
                   LEFT JOIN site_registry sr ON ce.site_id = sr.site_id
                   ORDER BY ce.start_ts DESC LIMIT 100"""
            ).fetchall()
        return jsonify(_pf_filter([dict(r) for r in rows]))
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/billing/true-up", methods=["GET"])
@require_role("finance", "admin", "analyst", access=ACCESS_PORTFOLIO)
def api_billing_trueup():
    """Wrapped contract for loadBillingTrueup (dashboard.html expects d.true_ups).

    Frontend reads: project_co, settlement_year, billed_kwh, actual_kwh.
    meter_trueup has no USD columns — the only numeric pair is meter_kwh
    (billed, from the utility meter) vs logger_kwh (actual, from the site
    datalogger). A prior version of this endpoint aliased these directly into
    `billed_revenue_usd`/`actual_revenue_usd`, which rendered with a `$` prefix
    in the UI — a real kWh quantity (e.g. 148,902.3) read as a dollar figure.
    Computing true settlement dollars requires the PPA rate that applied for
    that period (escalators/tiers via ppa_rate_schedule), which this endpoint
    doesn't join — deferred rather than faked.
    """
    period = request.args.get("period", "")
    conn = get_connection("om")
    try:
        if period:
            year, month = period.split("-")
            rows = conn.execute(
                """SELECT mt.*, sr.short_name FROM meter_trueup mt
                   LEFT JOIN site_registry sr ON mt.site_id = sr.site_id
                   WHERE mt.period_year = %s AND mt.period_month = %s
                   ORDER BY mt.project_co""",
                (int(year), int(month))
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT mt.*, sr.short_name FROM meter_trueup mt
                   LEFT JOIN site_registry sr ON mt.site_id = sr.site_id
                   ORDER BY mt.period_year DESC, mt.period_month DESC, mt.project_co
                   LIMIT 100"""
            ).fetchall()
        true_ups = []
        for r in _pf_filter([dict(r) for r in rows]):
            meter, logger_kwh = r.get("meter_kwh"), r.get("logger_kwh")
            # A logger total of 0 beside metered energy is "the logger was not
            # read", not "the site produced nothing": September 2026 rendered
            # five LLCs at -100% (2026-11-13). Unknown is None, never 0.
            known = logger_kwh is not None and not (float(logger_kwh) == 0 and (meter or 0) > 0)
            true_ups.append({
                "project_co": r.get("project_co"),
                "settlement_year": r.get("period_year"),
                "settlement_month": r.get("period_month"),
                "billed_kwh": meter,
                "actual_kwh": logger_kwh if known else None,
                "variance_kwh": (float(logger_kwh) - float(meter or 0)) if known else None,
                "logger_days": r.get("logger_days"),
            })
        return jsonify({"true_ups": true_ups})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/finance/budget", methods=["GET"])
@require_role("finance", "admin", "analyst", access=ACCESS_PORTFOLIO)
def api_finance_budget():
    """Wrapped contract for loadFinBudget (dashboard.html expects d.categories).

    Frontend reads: category, budgeted, actual (variance and % used are derived
    client-side). budgeted = SUM(budget.amount) per line_item; actual =
    SUM(fact_budget_variance.actual_amount) per category — the warehouse fact in
    the same office_manager DB, populated by core/warehouse_builder.py from
    invoice_history. Aggregated across the caller's portfolio scope.
    """
    year_arg = request.args.get("year", 2026)
    try:
        year = int(year_arg)
    except (TypeError, ValueError):
        return jsonify({"error": "year must be an integer"}), 400
    conn = get_connection("office_manager")
    try:
        budgeted_rows = conn.execute(
            "SELECT project_co, line_item, amount FROM budget WHERE budget_year = %s",
            (year,)
        ).fetchall()
        budgeted = {}
        for r in _pf_filter([dict(x) for x in budgeted_rows]):
            cat = r.get("line_item")
            if not cat:
                continue
            budgeted[cat] = budgeted.get(cat, 0.0) + (r.get("amount") or 0)
        actual = {}
        try:
            actual_rows = conn.execute(
                "SELECT project_co, category, actual_amount FROM fact_budget_variance "
                "WHERE fiscal_year = %s",
                (year,)
            ).fetchall()
            for r in _pf_filter([dict(x) for x in actual_rows]):
                cat = r.get("category")
                if not cat:
                    continue
                actual[cat] = actual.get(cat, 0.0) + (r.get("actual_amount") or 0)
        except Exception as e:
            # Warehouse fact may not be materialized in every environment; the
            # budgeted-only view still satisfies the wrapped contract.
            logger.warning("fact_budget_variance unavailable: %s", e)
        categories = []
        for cat in sorted(set(budgeted) | set(actual)):
            categories.append({
                "category": cat,
                "budgeted": round(budgeted.get(cat, 0.0), 2),
                "actual": round(actual.get(cat, 0.0), 2),
            })
        return jsonify({"categories": categories})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/finance/budget", methods=["POST"])
@require_role("finance", "admin")
def api_finance_budget_post():
    data = request.get_json(force=True)
    # a write naming an entity is a write to that entity's portfolio
    if not _llc_in_scope(data.get("project_co")):
        return jsonify({"error": "unknown project company"}), 404
    conn = get_connection("office_manager")
    try:
        conn.execute(
            """INSERT INTO budget (project_co, budget_year, line_item, period_month, amount, notes)
               VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (project_co, budget_year, line_item, period_month)
               DO UPDATE SET amount = EXCLUDED.amount, notes = EXCLUDED.notes""",
            (data.get("project_co"), int(data.get("budget_year", 2026)),
             data.get("line_item"), data.get("period_month"),
             float(data.get("amount", 0)), data.get("notes"))
        )
        # Without this commit, close() -> pool.putconn() rolls the write
        # back and the change is silently discarded.
        conn.commit()
        return jsonify({"status": "upserted"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/finance/allocation-rules", methods=["GET"])
@require_role("finance", "admin", "analyst")
def api_allocation_rules():
    conn = get_connection("office_manager")
    try:
        rows = conn.execute("SELECT * FROM cost_allocation_rules WHERE active = TRUE ORDER BY source_cost_type").fetchall()
        return jsonify([dict(r) for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/finance/allocation-rules", methods=["POST"])
@require_role("finance", "admin")
def api_allocation_rules_post():
    data = request.get_json(force=True)
    conn = get_connection("office_manager")
    try:
        conn.execute(
            """INSERT INTO cost_allocation_rules (source_cost_type, method, weights, active)
               VALUES (%s,%s,%s,%s)""",
            (data.get("source_cost_type"), data.get("method"),
             json.dumps(data.get("weights")), data.get("active", True))
        )
        # Without this commit, close() -> pool.putconn() rolls the write
        # back and the change is silently discarded.
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

def enrich_contract(row: dict, today: date | None = None) -> dict:
    """Fill end date, status and rate from ``terms`` where the columns are empty.

    The contracts table carries ``terms`` JSON (term_years, rate_per_kwh,
    annual_rent ...) but no status column, and end_date is usually NULL — so
    the Contracts tab showed "0 active" of 15 with every End/Status/Rate blank
    (2026-11-13). Derived values are marked: nothing is written back.
    """
    today = today or date.today()
    out = dict(row)
    terms = out.get("terms")
    if isinstance(terms, str):
        try:
            terms = json.loads(terms)
        except ValueError:
            terms = {}
    terms = terms if isinstance(terms, dict) else {}

    def _d(v):
        try:
            return v if isinstance(v, date) and not isinstance(v, datetime) \
                else datetime.fromisoformat(str(v)[:10]).date()
        except (TypeError, ValueError):
            return None

    start, end = _d(out.get("start_date")), _d(out.get("end_date"))
    derived_end = False
    if end is None and start is not None and terms.get("term_years"):
        try:
            years = int(float(terms["term_years"]))
            end = start.replace(year=start.year + years)
            derived_end = True
        except (TypeError, ValueError):
            end = None
    if start is not None and start > today:
        status = "upcoming"
    elif end is not None and end < today:
        status = "expired"
    elif end is not None and (end - today).days <= 365:
        status = "expiring_soon"
    elif start is not None:
        status = "active"
    else:
        status = None
    rate = None
    if terms.get("rate_per_kwh") is not None:
        rate = f"${float(terms['rate_per_kwh']):.4f}/kWh"
    elif terms.get("annual_rent"):          # a zero rent is "no rent", not "$0/yr"
        rate = f"${float(terms['annual_rent']):,.0f}/yr"
    out["start_date"] = str(start) if start else None
    out["end_date"] = str(end) if end else None
    out["end_date_derived"] = derived_end
    out["status"] = out.get("status") or status
    out["rate"] = out.get("rate") or rate
    out["term_years"] = terms.get("term_years")
    return out


@finance_bp.route("/api/contracts", methods=["GET"])
@require_role("finance", "admin", "analyst", access=ACCESS_PORTFOLIO)
def api_contracts():
    llc = request.args.get("llc", "")
    ctype = request.args.get("type", "")
    conn = get_connection("office_manager")
    try:
        q = "SELECT * FROM contracts WHERE 1=1"
        params = []
        if llc:
            q += " AND project_co = %s"
            params.append(llc)
        if ctype:
            q += " AND contract_type = %s"
            params.append(ctype)
        q += " ORDER BY end_date DESC NULLS LAST"
        rows = conn.execute(q, params).fetchall()
        return jsonify([enrich_contract(r) for r in _pf_filter([dict(r) for r in rows])])
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/contracts/<int:contract_id>", methods=["GET"])
@require_role("finance", "admin", "analyst")
def api_contract_detail(contract_id):
    conn = get_connection("office_manager")
    try:
        row = conn.execute("SELECT * FROM contracts WHERE contract_id = %s", (contract_id,)).fetchone()
        if not row or not _llc_in_scope(row["project_co"]):
            return jsonify({"error": "not found"}), 404
        return jsonify(dict(row))
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/contracts", methods=["POST"])
@require_role("finance", "admin")
def api_contracts_post():
    data = request.get_json(force=True)
    if not _llc_in_scope(data.get("project_co")):
        return jsonify({"error": "unknown project company"}), 404
    conn = get_connection("office_manager")
    try:
        conn.execute(
            """INSERT INTO contracts (counterparty, contract_type, project_co, start_date, end_date,
               key_dates, terms, document_ref)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (data.get("counterparty"), data.get("contract_type"), data.get("project_co"),
             data.get("start_date"), data.get("end_date"),
             json.dumps(data.get("key_dates", [])), json.dumps(data.get("terms", {})),
             data.get("document_ref"))
        )
        # Without this commit, close() → pool.putconn() rolls the INSERT back
        # and the contract is silently discarded.
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/contracts/<int:contract_id>", methods=["PUT"])
@require_role("finance", "admin")
def api_contracts_put(contract_id):
    data = request.get_json(force=True)
    conn = get_connection("office_manager")
    try:
        current = conn.execute("SELECT project_co FROM contracts WHERE contract_id = %s",
                               (contract_id,)).fetchone()
        # Both the contract as it stands and the entity it is being moved to.
        if (current is None or not _llc_in_scope(current["project_co"])
                or not _llc_in_scope(data.get("project_co"))):
            return jsonify({"error": "not found"}), 404
        conn.execute(
            """UPDATE contracts SET counterparty=%s, contract_type=%s, project_co=%s,
               start_date=%s, end_date=%s, key_dates=%s, terms=%s, document_ref=%s,
               updated_at=NOW() WHERE contract_id=%s""",
            (data.get("counterparty"), data.get("contract_type"), data.get("project_co"),
             data.get("start_date"), data.get("end_date"),
             json.dumps(data.get("key_dates", [])), json.dumps(data.get("terms", {})),
             data.get("document_ref"), contract_id)
        )
        # Without this commit, close() -> pool.putconn() rolls the write
        # back and the change is silently discarded.
        conn.commit()
        return jsonify({"status": "updated"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/contracts/upcoming", methods=["GET"])
@require_role("finance", "admin", "analyst")
def api_contracts_upcoming():
    days = int(request.args.get("days", 60))
    conn = get_connection("office_manager")
    try:
        from datetime import date, timedelta
        today = date.today()
        horizon = today + timedelta(days=days)
        contracts = conn.execute("SELECT contract_id, counterparty, contract_type, project_co, key_dates FROM contracts").fetchall()
        contracts = _pf_filter([dict(c) for c in contracts])
        alerts = []
        for c in contracts:
            kd = c["key_dates"]
            if isinstance(kd, str):
                kd = json.loads(kd)
            if not kd:
                continue
            for item in kd:
                d = item.get("date")
                if not d:
                    continue
                if isinstance(d, str):
                    d = date.fromisoformat(d)
                if today <= d <= horizon:
                    alerts.append({
                        "contract_id": c["contract_id"],
                        "counterparty": c["counterparty"],
                        "type": c["contract_type"],
                        "project_co": c["project_co"],
                        "label": item.get("label", ""),
                        "date": str(d),
                        "days_until": (d - today).days,
                    })
        alerts.sort(key=lambda x: x["days_until"])
        return jsonify(alerts)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/accounting/po-lines", methods=["GET"])
@require_role("finance", "admin")
def api_po_lines():
    conn = get_connection("om")
    try:
        rows = conn.execute("SELECT * FROM po_lines ORDER BY created_at DESC LIMIT 100").fetchall()
        return jsonify([dict(r) for r in rows])
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/accounting/po-lines", methods=["POST"])
@require_role("finance", "admin")
def api_po_lines_post():
    data = request.get_json(force=True)
    conn = get_connection("om")
    try:
        conn.execute(
            """INSERT INTO po_lines (invoice_id, project_co, vendor, description, amount, budget_line)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (data.get("invoice_id"), data.get("project_co"), data.get("vendor"),
             data.get("description"), float(data.get("amount", 0)), data.get("budget_line"))
        )
        # Without this commit, close() -> pool.putconn() rolls the write
        # back and the change is silently discarded.
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/finance/environmental", methods=["GET"])
@require_role("finance", "admin", "analyst")
def api_finance_environmental():
    conn = get_connection("finance")
    try:
        rows = conn.execute("SELECT * FROM environmental_assets ORDER BY vintage_year, asset_type").fetchall()
        return jsonify(_pf_filter([dict(r) for r in rows]))
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/finance/environmental", methods=["POST"])
@require_role("finance", "admin")
def api_finance_environmental_post():
    data = request.get_json(force=True)
    # a write naming an entity is a write to that entity's portfolio
    if not _llc_in_scope(data.get("project_co")):
        return jsonify({"error": "unknown project company"}), 404
    conn = get_connection("finance")
    try:
        conn.execute(
            """INSERT INTO environmental_assets (project_co, asset_type, vintage_year, quantity, unit_price, status, registry)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (data.get("project_co"), data.get("asset_type"), int(data.get("vintage_year", 2026)),
             float(data.get("quantity", 0)), float(data.get("unit_price", 0)),
             data.get("status", "pending"), data.get("registry"))
        )
        # Without this commit, close() -> pool.putconn() rolls the write
        # back and the change is silently discarded.
        conn.commit()
        return jsonify({"status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/finance/depreciation", methods=["GET"])
@require_role("finance", "admin", "analyst")
def api_finance_depreciation():
    llc = request.args.get("llc", "")
    conn = get_connection("finance")
    try:
        q = "SELECT * FROM depreciation_schedule WHERE 1=1"
        params = []
        if llc:
            q += " AND project_co = %s"
            params.append(llc)
        q += " ORDER BY project_co, asset_type, year"
        rows = conn.execute(q, params).fetchall()
        return jsonify(_pf_filter([dict(r) for r in rows]))
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        conn.close()

@finance_bp.route("/api/finance/report-packs", methods=["GET"])
@require_role("finance", "admin")
def api_finance_report_packs():
    """F6 — generated lender/investor report packs with download paths."""
    try:
        with get_connection("office_manager") as conn:
            rows = conn.execute(
                "SELECT * FROM report_packs ORDER BY generated_at DESC LIMIT 200"
            ).fetchall()
            return jsonify([dict(r) for r in rows
                            if _portfolio_visible(r["project_co"])])
    except Exception:
        logger.exception("report packs list failed")
        return jsonify([])

@finance_bp.route("/api/market/prices", methods=["GET"])
@require_role("admin", "analyst")
def api_market_prices():
    """B2 — Current market/LMP prices from tariff_schedule."""
    try:
        with get_connection("om") as conn:
            rows = conn.execute(
                "SELECT rate_name, rate_type, effective_date, value, unit, source "
                "FROM tariff_schedule WHERE rate_type = 'energy' "
                "ORDER BY effective_date DESC LIMIT 200"
            ).fetchall()
            return jsonify([dict(r) for r in rows])
    except Exception:
        logger.exception("market prices list failed")
        return jsonify([])
