#!/usr/bin/env python3
"""sync_finance_terms.py — Phase 9: config terms → database.

Syncs the per-tenant contract/financing term configs into their owner tables
and generates payment schedules through the finance engines:

  config/contracts.json            → office_manager.contracts
                                     + om.ppa_rate_schedule       (ppa rate)
                                     + om.ppa_production_guarantees
  config/debt.json                 → finance.debt_instruments + covenants
                                     + finance.debt_schedule      (amortization engine)
  config/leases.json               → finance.sale_leasebacks
                                     + finance.slb_schedule       (leaseback engine)
  config/tax-equity.json           → finance.tax_equity_partnerships
  config/production-baseline.json  → om.performance_baseline
                                     (absent LLCs: DERIVED from entities.json
                                      system_kw_dc × hours × cf_default_pct)

Idempotent (delete-and-replace per natural key). Entries with null financial
amounts (placeholders pending Phase 10 AI contract ingestion) are synced for
display but schedule generation is SKIPPED and reported.

Usage:
    python3 scripts/sync_finance_terms.py [--dry-run]
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


# Config files the sync could not find. Reported and exit-coded at the end so
# a missing input is never mistaken for "nothing to do".
MISSING_CONFIGS: list[str] = []


def _cfg(name: str, key: str) -> list:
    """Load a list out of a tenant config, local copy first.

    This joined ROOT/"config" directly, so it read the SANITIZED TEMPLATE while
    the real data sat in config/local/. The templates carry empty lists — 0
    contracts, 0 leases, 0 debt instruments against 15 / 19 / 1 real ones — so
    every sync looped zero times, printed "0 with schedules", exited 0 and was
    reported as a LOW-risk success. Nothing ever reached the database.

    The swallowed FileNotFoundError made it worse: a missing file was
    indistinguishable from an empty one. Missing inputs are now recorded and
    reported, and the script exits non-zero, so a sync that could not find its
    data never again reports itself as a clean success with nothing to do. The
    other sections still run — one absent config should not block the rest.
    """
    from core.config_loader import config_path
    resolved = config_path(f"{name}.json")
    if not resolved.exists():
        MISSING_CONFIGS.append(f"{name}.json")
        print(f"  ERROR: {name}.json not found (looked in config/local/ then config/) "
              f"— {key} NOT synced")
        return []
    with open(resolved) as f:
        data = json.load(f).get(key, [])
    if not data:
        print(f"  WARNING: {resolved} has no '{key}' entries — nothing to sync")
    return data


def sync_contracts(dry: bool) -> None:
    from db.connection import get_connection
    contracts = _cfg("contracts", "contracts")
    if dry:
        print(f"[DRY] contracts: {len(contracts)}")
        return
    with get_connection("office_manager") as conn:
        for c in contracts:
            conn.execute(
                "DELETE FROM contracts WHERE project_co = %s AND contract_type = %s "
                "AND counterparty = %s",
                (c["project_co"], c["contract_type"], c["counterparty"]),
            )
            conn.execute(
                "INSERT INTO contracts (counterparty, contract_type, project_co, "
                "start_date, end_date, key_dates, terms) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (c["counterparty"], c["contract_type"], c["project_co"],
                 c.get("start_date"), c.get("end_date"),
                 json.dumps(c.get("key_dates") or []),
                 json.dumps(c.get("terms") or {})),
            )
    print(f"contracts: {len(contracts)} synced")

    # PPA rate + production guarantees → om_db (skip offset entities)
    from core.portfolio import is_offset_entity
    ppa = [c for c in contracts if c["contract_type"] == "ppa"
           and not is_offset_entity(c["project_co"])]
    n_offset = sum(1 for c in contracts
                   if c["contract_type"] == "ppa" and is_offset_entity(c["project_co"]))
    if n_offset:
        print(f"  SKIP {n_offset} offset entities (no PPA rate/guarantee)")
    with get_connection("om") as conn:
        n_rate = n_guar = 0
        for c in ppa:
            t = c.get("terms") or {}
            rate = t.get("rate_per_kwh")
            if rate:
                row = conn.execute(
                    "SELECT rate_id FROM ppa_rate_schedule WHERE project_co = %s "
                    "AND base_rate_per_kwh = %s LIMIT 1",
                    (c["project_co"], rate)).fetchone()
                if row:
                    conn.execute(
                        "UPDATE ppa_rate_schedule SET escalator_pct = %s, "
                        "effective_date = COALESCE(%s, effective_date) "
                        "WHERE rate_id = %s",
                        (t.get("escalator_pct") or 0, c.get("start_date"), row["rate_id"]))
                else:
                    conn.execute(
                        "INSERT INTO ppa_rate_schedule "
                        "(project_co, effective_date, structure, base_rate_per_kwh, "
                        " escalator_pct) VALUES (%s, %s, 'flat', %s, %s)",
                        (c["project_co"], c.get("start_date") or date.today(),
                         rate, t.get("escalator_pct") or 0))
                    n_rate += 1
            g = t.get("production_guarantee")
            conn.execute(
                "DELETE FROM ppa_production_guarantees WHERE project_co = %s",
                (c["project_co"],))  # guarantee_schedule rows cascade
            if g and g.get("guaranteed_kwh_per_year"):
                row = conn.execute(
                    "INSERT INTO ppa_production_guarantees "
                    "(project_co, guarantee_type, guaranteed_value, measurement, "
                    " shortfall_rate, guarantee_model, model_params, basis, "
                    " start_date, end_date) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "RETURNING guarantee_id",
                    (c["project_co"], g.get("type", "annual_kwh"),
                     g["guaranteed_kwh_per_year"],
                     g.get("measurement", "rolling_12mo"),
                     g.get("shortfall_rate_per_kwh") or 0,
                     g.get("model", "fixed_annual_kwh"),
                     json.dumps(g.get("params") or {}),
                     g.get("basis"), c.get("start_date"), c.get("end_date"))).fetchone()
                gid = row["guarantee_id"]
                for yr, kwh in enumerate(g.get("year_schedule") or [], start=1):
                    conn.execute(
                        "INSERT INTO guarantee_schedule (guarantee_id, contract_year, "
                        "guaranteed_kwh) VALUES (%s, %s, %s)", (gid, yr, kwh))
                n_guar += 1
    print(f"ppa_rate_schedule: +{n_rate} · ppa_production_guarantees: {n_guar}")


def sync_debt(dry: bool) -> None:
    from db.connection import get_connection
    instruments = _cfg("debt", "instruments")
    if dry:
        print(f"[DRY] debt instruments: {len(instruments)}")
        return
    from core.finance.amortization import generate_schedule
    n_full = n_skip = 0
    # Instruments are replaced by (project_co, lender, facility_type). Two config
    # entries sharing all three would silently replace each other, so refuse.
    seen: dict = {}
    for i in instruments:
        key = (i.get("project_co"), i.get("lender"), i.get("name", "term loan"))
        if key in seen:
            MISSING_CONFIGS.append(f"debt.json: instruments {seen[key]!r} and "
                                   f"{i.get('id')!r} share (project_co, lender, name)")
            print(f"  ERROR: debt instruments {seen[key]!r} and {i.get('id')!r} would "
                  f"replace each other - give them distinct 'name' values")
            return
        seen[key] = i.get("id")
    with get_connection("finance") as conn:
        for i in instruments:
            # rate_pct == 0 is a real (interest-free) note, not a placeholder:
            # a truthiness test skipped it. Only None/empty marks a placeholder.
            if not (i.get("principal") and i.get("rate_pct") is not None
                    and i.get("term_years")):
                n_skip += 1
                print(f"  SKIP schedule (placeholder amounts): {i.get('id')} "
                      f"[{i.get('project_co')}]")
                continue
            if i.get("actual_schedule"):
                # executed amortization schedule provided — load verbatim
                # (children first: debt_schedule FKs the instrument, no cascade)
                for child in ("debt_schedule", "covenants"):
                    conn.execute(
                        f"DELETE FROM {child} WHERE instrument_id IN "
                        "(SELECT id FROM debt_instruments WHERE project_co = %s AND lender = %s "
                        "AND facility_type = %s)",
                        (i["project_co"], i["lender"], i.get("name", "term loan")))
                conn.execute("DELETE FROM debt_instruments WHERE project_co = %s AND lender = %s "
                             "AND facility_type = %s",
                             (i["project_co"], i["lender"], i.get("name", "term loan")))
                row = conn.execute(
                    "INSERT INTO debt_instruments (project_co, lender, facility_type, "
                    "principal, rate_pct, rate_type, payment_frequency, status) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 'monthly', 'active') RETURNING id",
                    (i["project_co"], i["lender"], i.get("name", "term loan"),
                     i["principal"], i["rate_pct"], i.get("rate_type", "fixed"))).fetchone()
                iid = row["id"]
                cov = (i.get("covenants") or {})
                if cov.get("min_dscr"):
                    conn.execute(
                        "INSERT INTO covenants (instrument_id, covenant_type, threshold, "
                        "measurement_freq, description) VALUES (%s, 'min_dscr', %s, "
                        "'quarterly', %s)",
                        (iid, cov["min_dscr"], cov.get("notes") or i.get("name")))
                if cov.get("dscr_reserve_trigger"):
                    conn.execute(
                        "INSERT INTO covenants (instrument_id, covenant_type, threshold, "
                        "measurement_freq, description) VALUES (%s, 'dscr_reserve_trigger', %s, "
                        "'quarterly', 'DSCR Reserve Period trigger')",
                        (iid, cov["dscr_reserve_trigger"]))
                conn.execute("DELETE FROM debt_schedule WHERE instrument_id = %s", (iid,))
                # merge same-date events (e.g. regular payment + principal paydown
                # on the same day) — debt_schedule is unique on (instrument, date)
                merged: dict = {}
                order: list = []
                for p in i["actual_schedule"]:
                    if p["date"] not in merged:
                        merged[p["date"]] = dict(p)
                        order.append(p["date"])
                    else:
                        m0 = merged[p["date"]]
                        m0["principal_paid"] += p["principal_paid"]
                        m0["interest_paid"] += p["interest_paid"]
                        m0["ending_balance"] = p["ending_balance"]
                bal = i["principal"]
                for dt in order:
                    p = merged[dt]
                    conn.execute(
                        "INSERT INTO debt_schedule (instrument_id, payment_date, "
                        "beginning_balance, principal_payment, interest_payment, "
                        "ending_balance) VALUES (%s, %s, %s, %s, %s, %s)",
                        (iid, p["date"], bal, p["principal_paid"],
                         p["interest_paid"], p["ending_balance"]))
                    bal = p["ending_balance"]
                n_full += 1
                continue
            for child in ("debt_schedule", "covenants"):
                conn.execute(
                    f"DELETE FROM {child} WHERE instrument_id IN "
                    "(SELECT id FROM debt_instruments WHERE project_co = %s AND lender = %s "
                    "AND facility_type = %s)",
                    (i["project_co"], i["lender"], i.get("name", "term loan")))
            conn.execute("DELETE FROM debt_instruments WHERE project_co = %s AND lender = %s "
                         "AND facility_type = %s",
                         (i["project_co"], i["lender"], i.get("name", "term loan")))
            row = conn.execute(
                "INSERT INTO debt_instruments (project_co, lender, facility_type, "
                "principal, rate_pct, rate_type, payment_frequency, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'monthly', 'active') RETURNING id",
                (i["project_co"], i["lender"], i.get("name", "term loan"),
                 i["principal"], i["rate_pct"], i.get("rate_type", "fixed"))).fetchone()
            iid = row["id"]
            cov = (i.get("covenants") or {})
            if cov.get("min_dscr"):
                conn.execute(
                    "INSERT INTO covenants (instrument_id, covenant_type, threshold, "
                    "measurement_freq, description) VALUES (%s, 'min_dscr', %s, "
                    "'quarterly', %s)",
                    (iid, cov["min_dscr"], i.get("name")))
            sched = generate_schedule({
                "instrument_id": iid,
                "original_principal": i["principal"],
                "annual_rate_pct": i["rate_pct"] * (100 if i["rate_pct"] < 1 else 1),
                "term_months": int(i["term_years"] * 12),
                "first_payment_date": date.fromisoformat(i["start_date"])
                if i.get("start_date") else date.today(),
                "amort_method": i.get("amort_method", "level"),
            })
            conn.execute("DELETE FROM debt_schedule WHERE instrument_id = %s", (iid,))
            for p in sched:
                conn.execute(
                    "INSERT INTO debt_schedule (instrument_id, payment_date, "
                    "beginning_balance, principal_payment, interest_payment, "
                    "ending_balance) VALUES (%s, %s, %s, %s, %s, %s)",
                     (iid,
                      p.get("due_date") or p.get("payment_date"),
                      p.get("opening_balance") or p.get("beginning_balance") or 0,
                      p.get("principal_due") or p.get("principal_payment") or 0,
                      p.get("interest_due") or p.get("interest_payment") or 0,
                      p.get("closing_balance") or p.get("ending_balance") or 0))
            n_full += 1
    print(f"debt: {n_full} with schedules, {n_skip} placeholder-skipped")


def sync_leases(dry: bool) -> None:
    from db.connection import get_connection
    leases = _cfg("leases", "leases")
    if dry:
        print(f"[DRY] leases: {len(leases)}")
        return
    from core.finance.leaseback import generate_slb_schedule
    n_full = n_terms_only = 0
    with get_connection("finance") as conn:
        for l in leases:
            lessor_label = l["lessor"] + (f" — {l['site_label']}" if l.get("site_label") else "")
            # ONE identity: the config lease id, stored as ext_id. The agent
            # (modules/sale-leaseback) already keys on ext_id; this sync used to
            # key on (project_co, lessor label) and never wrote ext_id, so
            # running both would have left two rows per lease. A row is found by
            # ext_id first, then adopted from the legacy (project_co, lessor
            # label) key if it has no ext_id yet. An existing row is UPDATED in
            # place — a DELETE + INSERT dropped every column the config does
            # not carry (security_deposit and site_label from Asset Terms
            # approvals; start_date, term_months, lease_type, rent_steps from
            # the sale-leaseback agent).
            ext_id = l.get("id")
            existing = None
            if ext_id:
                existing = conn.execute(
                    "SELECT slb_id, site_label FROM sale_leasebacks WHERE ext_id = %s",
                    (ext_id,)).fetchone()
            if existing is None:
                existing = conn.execute(
                    "SELECT slb_id, site_label FROM sale_leasebacks "
                    "WHERE project_co = %s AND lessor = %s AND ext_id IS NULL",
                    (l["project_co"], lessor_label)).fetchone()
            ebo_date = l.get("ebo_date")
            if not ebo_date and l.get("ebo_month") and l.get("start_date"):
                d0 = date.fromisoformat(l["start_date"])
                total = d0.month - 1 + int(l["ebo_month"])
                ebo_date = date(d0.year + total // 12, total % 12 + 1, 1).isoformat()
            status = "placeholder" if l.get("_status") else "active"
            if existing is not None:
                conn.execute(
                    "UPDATE sale_leasebacks SET ext_id = COALESCE(%s, ext_id), "
                    "sale_price = %s, base_rent_monthly = %s, term_years = %s, "
                    "ebo_date = %s, ebo_price = %s, status = %s, "
                    "site_label = COALESCE(%s, site_label) WHERE slb_id = %s",
                    (ext_id, l.get("sale_price"), l.get("base_rent_monthly"),
                     l.get("term_years"), ebo_date, l.get("ebo_price"), status,
                     l.get("site_label"), existing["slb_id"]))
                row = {"slb_id": existing["slb_id"]}
            else:
                row = conn.execute(
                    "INSERT INTO sale_leasebacks (ext_id, project_co, lessor, sale_price, "
                    "base_rent_monthly, term_years, ebo_date, ebo_price, status, "
                    "site_label) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING slb_id",
                    (ext_id, l["project_co"], lessor_label, l.get("sale_price"),
                     l.get("base_rent_monthly"), l.get("term_years"),
                     ebo_date, l.get("ebo_price"), status,
                     l.get("site_label"))).fetchone()
            sid = row["slb_id"]
            conn.execute("DELETE FROM slb_schedule WHERE slb_id = %s", (sid,))
            if l.get("rent_steps") and l.get("start_date"):
                # stepped rent schedule from the financial model (authoritative)
                conn.execute("DELETE FROM slb_schedule WHERE slb_id = %s", (sid,))
                d0 = date.fromisoformat(l["start_date"])
                y, m = d0.year, d0.month
                period = 1
                for step in l["rent_steps"]:
                    for _ in range(int(step["months"])):
                        conn.execute(
                            "INSERT INTO slb_schedule (slb_id, period_no, due_date, "
                            "rent_due, principal_component, interest_component) "
                            "VALUES (%s, %s, %s, %s, 0, 0)",
                            (sid, period, date(y, m, 1), step["monthly_payment"]))
                        period += 1
                        m += 1
                        if m > 12:
                            y, m = y + 1, 1
                n_full += 1
            elif l.get("base_rent_monthly") and l.get("term_years"):
                sched = generate_slb_schedule(
                    slb_id=sid,
                    base_rent=l["base_rent_monthly"],
                    term_months=int(l["term_years"] * 12),
                    start_date=date.fromisoformat(l["start_date"])
                    if l.get("start_date") else date.today(),
                    rent_escalator_pct=l.get("rent_escalator_pct") or 0,
                    lease_type=l.get("lease_type", "operating"),
                )
                conn.execute("DELETE FROM slb_schedule WHERE slb_id = %s", (sid,))
                for p in sched:
                    conn.execute(
                        "INSERT INTO slb_schedule (slb_id, period_no, due_date, "
                        "rent_due, principal_component, interest_component) "
                        "VALUES (%s, %s, %s, %s, %s, %s)",
                        (sid, p.get("period_no"),
                         p.get("due_date") or p.get("payment_date"),
                         p.get("rent_due") or p.get("payment_amount") or 0,
                         p.get("principal_component") or 0,
                         p.get("interest_component") or 0))
                n_full += 1
            else:
                n_terms_only += 1
    print(f"sale_leasebacks: {n_full} with schedules, {n_terms_only} terms-only (placeholder)")


def sync_tax_equity(dry: bool) -> None:
    from db.connection import get_connection
    partnerships = _cfg("tax-equity", "partnerships")
    if dry:
        print(f"[DRY] tax-equity partnerships: {len(partnerships)}")
        return
    with get_connection("finance") as conn:
        for p in partnerships:
            # UPSERT on the table's UNIQUE(project_co). The previous DELETE +
            # INSERT hit a foreign key from te_allocations (and
            # te_capital_accounts) as soon as the engine had written a row, so
            # the next sync would have failed. Columns the config does not
            # declare keep their stored value (COALESCE) instead of being reset.
            conn.execute(
                "INSERT INTO tax_equity_partnerships (project_co, investor_name, "
                "structure_type, agreement_date, asset_basis, target_flip_date, "
                "investor_share_pct, sponsor_share_pct, itc_pct, status) "
                "VALUES (%s, %s, 'partnership_flip', %s, %s, %s, %s, %s, %s, 'active') "
                "ON CONFLICT (project_co) DO UPDATE SET "
                "investor_name = EXCLUDED.investor_name, "
                "agreement_date = COALESCE(EXCLUDED.agreement_date, tax_equity_partnerships.agreement_date), "
                "asset_basis = COALESCE(EXCLUDED.asset_basis, tax_equity_partnerships.asset_basis), "
                "target_flip_date = COALESCE(EXCLUDED.target_flip_date, tax_equity_partnerships.target_flip_date), "
                "investor_share_pct = COALESCE(EXCLUDED.investor_share_pct, tax_equity_partnerships.investor_share_pct), "
                "sponsor_share_pct = COALESCE(EXCLUDED.sponsor_share_pct, tax_equity_partnerships.sponsor_share_pct), "
                "itc_pct = COALESCE(EXCLUDED.itc_pct, tax_equity_partnerships.itc_pct)",
                (p["project_co"], p["investor_name"], p.get("agreement_date"),
                 p.get("asset_basis"), p.get("target_flip_date"),
                 p.get("investor_share_pct"), p.get("sponsor_share_pct"),
                 p.get("itc_pct")))
    print(f"tax_equity_partnerships: {len(partnerships)} synced")


def sync_baseline(dry: bool) -> None:
    """performance_baseline: config profiles first; derived fallback per LLC."""
    from db.connection import get_connection
    cfg = {b["project_co"]: b for b in _cfg("production-baseline", "baselines")}
    from core.config_loader import config_path
    entities = json.load(open(config_path("entities.json")))["entities"]
    if dry:
        print(f"[DRY] baseline: {len(cfg)} configured, derive rest")
        return
    n_cfg = n_derived = 0
    with get_connection("om") as conn:
        for e in entities:
            llc = e["legal_name"]
            row = conn.execute(
                "SELECT site_id FROM site_registry WHERE project_co = %s", (llc,)).fetchone()
            if not row:
                continue
            site_id = row["site_id"]
            b = cfg.get(llc)
            if b:
                p50 = b["monthly_p50_kwh"]
                p90 = b.get("monthly_p90_kwh") or [round(v * 0.9) for v in p50]
                n_cfg += 1
            else:
                kw = e.get("system_kw_dc") or 0
                # cf_default_pct is a DAYLIGHT-hours capacity factor (house model:
                # kW x daylight_hours x days x CF) — using 24h here would ~double
                # expected energy. Conventional fallbacks when unset.
                cf = e.get("cf_default_pct") or 25.0
                daylight = e.get("daylight_hours_default") or 12.0
                if not kw:
                    continue
                p50 = [round(kw * daylight * calendar.monthrange(2025, m)[1] * cf / 100.0)
                       for m in range(1, 13)]
                p90 = [round(v * 0.9) for v in p50]
                n_derived += 1
            conn.execute("DELETE FROM performance_baseline WHERE site_id = %s", (site_id,))
            for m in range(12):
                conn.execute(
                    "INSERT INTO performance_baseline (site_id, month, p50_kwh, p90_kwh) "
                    "VALUES (%s, %s, %s, %s)",
                    (site_id, m + 1, p50[m], p90[m]))
    print(f"performance_baseline: {n_cfg} from config, {n_derived} derived "
          f"(flat-CF model — replace with PVsyst/financial-model P50s)")


def sync_lease_covenants(dry: bool) -> None:
    """Load entity-scoped coverage-ratio covenants from leases.json.

    These come from sale-leaseback documents, so they attach to a project
    company rather than a debt_instrument — four of the five entities carrying
    one have no instrument at all. Before covenants.project_co existed they had
    nowhere to live, covenant_min fell back to 0.00, and every DSCR passed.
    """
    from db.connection import get_connection
    covs = _cfg("leases", "covenants")
    if dry:
        print(f"[DRY] lease covenants: {len(covs)}")
        for c in covs:
            print(f"    {c['project_co']}: {c['covenant_type']} "
                  f"{c.get('operator','>=')} {c['threshold']} ({c.get('measurement_freq')})")
        return
    if not covs:
        return
    n = 0
    with get_connection("finance") as conn:
        for c in covs:
            # Replace by (entity, type) so a re-read of the documents updates
            # rather than duplicating.
            conn.execute(
                "DELETE FROM covenants WHERE project_co = %s AND covenant_type = %s",
                (c["project_co"], c["covenant_type"]))
            conn.execute(
                "INSERT INTO covenants (project_co, covenant_type, threshold, operator, "
                "measurement_freq, description, source_document) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (c["project_co"], c["covenant_type"], c["threshold"],
                 c.get("operator", ">="), c.get("measurement_freq", "annual"),
                 c.get("description"), c.get("source_document")))
            n += 1
    print(f"lease covenants: {n} synced (entity-scoped)")


def sync_reserves(dry: bool) -> None:
    """Derive reserve_accounts from the declarative specs in reserves.json.

    target_balance used to be a hand-maintained number in the config. It is now
    COMPUTED from the requirement rule — for Maplewood, three months of each
    lease's contractual rent — so the targets cannot drift from the leases they
    are derived from. current_balance is deliberately NOT written here: it is a
    measurement, owned by run_reserve_manager.py, and this sync must never
    overwrite an observed balance with a configured guess.
    """
    from db.connection import get_connection
    from core.finance.reserves import build_context, evaluate

    specs = _cfg("reserves", "reserves")
    leases = _cfg("leases", "leases")
    specs = [s for s in specs if "CHANGE_ME" not in str(s.get("project_co", ""))]

    if dry:
        print(f"[DRY] reserves: {len(specs)} spec(s)")
        for spec in specs:
            try:
                res = evaluate(spec, None, build_context(spec, leases))
            except ValueError as exc:
                print(f"  ERROR {spec.get('project_co')}: {exc}")
                MISSING_CONFIGS.append(f"reserves.json[{spec.get('project_co')}]")
                continue
            print(f"  {res['project_co']}: {len(res['components'])} component(s), "
                  f"required ${res['total_required']:,.2f}, "
                  f"deductions ${res['total_deductions']:,.2f}, "
                  f"balance needed ${res['balance_needed']:,.2f}")
        return
    if not specs:
        return

    n = 0
    with get_connection("finance") as conn:
        for spec in specs:
            try:
                res = evaluate(spec, None, build_context(spec, leases))
            except ValueError as exc:
                print(f"  ERROR {spec.get('project_co')}: {exc}")
                MISSING_CONFIGS.append(f"reserves.json[{spec.get('project_co')}]")
                continue
            prefix = spec.get("reserve_name", "reserve")
            wanted = {f"{prefix}_{name}": c["required"]
                      for name, c in res["components"].items()}

            # Report rows the spec no longer names — never delete them. They
            # carry reserve_balances history (a FK, and an audit trail), and a
            # rename is indistinguishable from a retirement here: the first run
            # of this sync tried to drop "Cedar Opportunity School" because the
            # lease label says "Cedar Opportunity", which would have discarded
            # its balance history to satisfy a spelling difference. Retiring a
            # reserve is a human decision.
            existing = conn.execute(
                "SELECT id, reserve_type FROM reserve_accounts WHERE project_co = %s "
                "AND reserve_type LIKE %s",
                (spec["project_co"], f"{prefix}_%"),
            ).fetchall()
            for row in existing:
                if row["reserve_type"] not in wanted:
                    print(f"  UNMATCHED (left in place, not synced): {row['reserve_type']} "
                          f"— no lease in leases.json produces this name. Rename the "
                          f"lease site_label or retire the reserve by hand.")

            for reserve_type, target in wanted.items():
                hit = conn.execute(
                    "SELECT id FROM reserve_accounts WHERE project_co = %s "
                    "AND reserve_type = %s",
                    (spec["project_co"], reserve_type),
                ).fetchone()
                if hit:
                    conn.execute(
                        "UPDATE reserve_accounts SET target_balance = %s, updated_at = NOW() "
                        "WHERE id = %s",
                        (target, hit["id"]))
                else:
                    conn.execute(
                        "INSERT INTO reserve_accounts (project_co, reserve_type, "
                        "target_balance) VALUES (%s, %s, %s)",
                        (spec["project_co"], reserve_type, target))
                n += 1
            print(f"  {spec['project_co']}: {len(wanted)} target(s), "
                  f"total ${res['total_required']:,.2f} "
                  f"(+ ${res['total_deductions']:,.2f} deductions "
                  f"= ${res['balance_needed']:,.2f} needed in the account)")
    print(f"reserve_accounts: {n} target(s) synced from {len(specs)} spec(s)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    dry = ap.parse_args().dry_run
    sync_contracts(dry)
    sync_debt(dry)
    sync_leases(dry)
    sync_tax_equity(dry)
    sync_baseline(dry)
    sync_lease_covenants(dry)
    sync_reserves(dry)

    if MISSING_CONFIGS:
        # Non-zero on purpose. Every one of these sections previously printed
        # "0 synced" and exited 0, which the dashboard and the supervisor both
        # read as a clean success — see run #963, "debt: 0 with schedules",
        # graded LOW risk while 15 contracts, 19 leases and 1 debt instrument
        # sat unread in config/local/.
        print(f"sync INCOMPLETE — {len(MISSING_CONFIGS)} config(s) not found: "
              f"{', '.join(MISSING_CONFIGS)}")
        sys.exit(1)
    print("sync complete")
