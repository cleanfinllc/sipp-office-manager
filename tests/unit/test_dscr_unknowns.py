"""WS11 items 2-5: unknown is not zero, and covenants are tested on their cadence.

Figures are explicit; every test fails against the pre-fix behaviour
(DSCR = inf when there is no debt service, unknown operator = PASS, a monthly
reading printed as the covenant verdict, a missing P&L row = CFADS 0, bank
balances selected by the payment-month label).
"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest

from core.finance.dscr import (compute_dscr, compute_monthly_dscr_for_llc,
                               compute_period_dscr, compute_portfolio_dscr,
                               evaluate_covenant, pick_month_end_balance)

ROOT = Path(__file__).resolve().parents[2]


def _monitor():
    spec = importlib.util.spec_from_file_location(
        "run_dscr_monitor", ROOT / "modules/dscr-monitor/scripts/run_dscr_monitor.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ── item 2 ───────────────────────────────────────────────────────────────────

def test_zero_debt_service_is_not_infinity():
    assert compute_dscr(12_000, 0, 0) is None


def test_zero_debt_service_has_named_state_and_no_pass():
    r = compute_monthly_dscr_for_llc(
        "Example Solar LLC", 2026, 9, cfads=12_000, debt_service=0, lease_rent=0,
        covenants=[{"metric": "dscr", "threshold": 1.20, "operator": ">=",
                    "measurement_freq": "annual"}])
    assert r["status"] == "NO DEBT SERVICE SCHEDULED"
    assert r["dscr"] is None and r["breach"] is None and r["indicative"] is False


def test_unknown_operator_raises_instead_of_passing():
    with pytest.raises(ValueError, match="operator"):
        evaluate_covenant(0.5, "=>", 1.20)


def test_unknown_metric_is_neither_pass_nor_fail():
    assert evaluate_covenant(None, ">=", 1.20) is None


def test_portfolio_leaves_unknown_entities_out():
    p = compute_portfolio_dscr([
        {"cfads": 120.0, "debt_service": 100.0, "breach": False},
        {"cfads": None, "debt_service": None, "breach": None},
    ])
    assert p["portfolio_dscr"] == 1.2 and p["unknown_count"] == 1
    assert compute_portfolio_dscr([{"cfads": 5, "debt_service": None}])["portfolio_dscr"] is None


# ── item 3 ───────────────────────────────────────────────────────────────────

def _year(cfads_by_month, ds=5_000.0, y=2026):
    return [{"period_year": y, "period_month": m, "cfads": c, "debt_service": ds}
            for m, c in cfads_by_month.items()]


def test_one_strong_summer_month_is_not_an_annual_pass():
    # July earns 20,000 (DSCR 4.0) but the other eleven months earn 4,000
    # (0.8): trailing-12 = (20,000 + 11*4,000) / 60,000 = 1.07 < 1.20 -> FAIL.
    cf = {m: 4_000.0 for m in range(1, 13)}
    cf[7] = 20_000.0
    res = compute_period_dscr(_year(cf), 2026, 12, 12, 1.20, ">=")
    assert res["dscr"] == 1.07 and res["status"] == "FAIL"
    # the single month on its own would have "passed"
    assert compute_dscr(20_000, 5_000, 0) == 4.0


def test_trailing_12_passes_on_the_ratio_of_sums():
    res = compute_period_dscr(_year({m: 7_000.0 for m in range(1, 13)}), 2026, 12, 12,
                              1.20, ">=")
    assert res["dscr"] == 1.4 and res["status"] == "PASS"


def test_window_crosses_the_year_boundary():
    rows = _year({11: 6_000.0, 12: 6_000.0}) + _year({1: 6_000.0}, y=2027)
    res = compute_period_dscr(rows, 2027, 1, 3, 1.0, ">=")
    assert res["status"] == "PASS" and res["missing"] == []


def test_missing_month_refuses_the_test():
    cf = {m: 7_000.0 for m in range(1, 13)}
    rows = [r for r in _year(cf) if r["period_month"] != 6]
    res = compute_period_dscr(rows, 2026, 12, 12, 1.20, ">=")
    assert res["status"] == "INSUFFICIENT DATA" and res["missing"] == ["2026-06"]
    assert res["dscr"] is None


def test_null_cfads_month_counts_as_missing():
    rows = _year({1: 7_000.0, 2: None, 3: 7_000.0})
    res = compute_period_dscr(rows, 2026, 3, 3, 1.0, ">=")
    assert res["status"] == "INSUFFICIENT DATA" and res["missing"] == ["2026-02"]


def test_no_covenant_and_no_debt_service_states():
    rows = _year({1: 7_000.0})
    assert compute_period_dscr(rows, 2026, 1, 1)["status"] == "NO COVENANT"
    zero = _year({1: 7_000.0}, ds=0.0)
    assert compute_period_dscr(zero, 2026, 1, 1, 1.2)["status"] == "NO DEBT SERVICE SCHEDULED"


# ── item 4 ───────────────────────────────────────────────────────────────────

class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, responders):
        self._r = responders

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        for key, rows in self._r.items():
            if key in sql:
                return _Rows(rows)
        raise AssertionError(f"unexpected SQL: {sql[:60]}")


def test_missing_pnl_row_is_unknown_not_zero(monkeypatch):
    m = _monitor()
    monkeypatch.setattr(m, "get_connection", lambda db: _Conn({"monthly_pnl": []}))
    monkeypatch.setattr(m, "_entity_cfg", lambda p: {})
    cfads, note = m._month_cfads("Example Solar LLC", 2026, 6, 5_000.0)
    assert cfads is None and "no monthly_pnl row for 2026-06" in note


def test_null_net_income_is_unknown_not_zero(monkeypatch):
    m = _monitor()
    monkeypatch.setattr(m, "get_connection",
                        lambda db: _Conn({"monthly_pnl": [{"net_income": None}]}))
    monkeypatch.setattr(m, "_entity_cfg", lambda p: {})
    assert m._month_cfads("Example Solar LLC", 2026, 6, 5_000.0)[0] is None


def test_real_zero_net_income_is_still_zero(monkeypatch):
    m = _monitor()
    monkeypatch.setattr(m, "get_connection",
                        lambda db: _Conn({"monthly_pnl": [{"net_income": 0.0}]}))
    monkeypatch.setattr(m, "_entity_cfg", lambda p: {})
    assert m._month_cfads("Example Solar LLC", 2026, 6, 5_000.0)[0] == 0.0


def test_monitor_recomputes_trailing_three_months():
    src = (ROOT / "modules/dscr-monitor/scripts/run_dscr_monitor.py").read_text()
    assert "RECOMPUTE_MONTHS = 3" in src and "trailing_months(target_year" in src


# ── exit code follows the TARGET month only ─────────────────────────────────

def _run_main(monkeypatch, capsys, unknown_months, no_schedule_months=()):
    """Drive main() for target 2026-09 (window Jul-Sep) with fakes only."""
    m = _monitor()
    monkeypatch.setattr(m, "get_connection", lambda db: _Conn(
        {"UNION": [{"project_co": "Example Solar LLC"}]}))
    monkeypatch.setattr(m, "_load_covenants", lambda conn, p: [])
    monkeypatch.setattr(
        m, "_month_inputs",
        lambda conn, p, y, mo: (5_000.0, 0.0, 0 if mo in no_schedule_months else 1))
    monkeypatch.setattr(
        m, "_month_cfads",
        lambda p, y, mo, ds: ((None, f"no monthly_pnl row for {y}-{mo:02d}")
                              if mo in unknown_months else (7_000.0, "pnl")))
    written = []
    monkeypatch.setattr(m, "_write_result", written.append)
    monkeypatch.setattr(m, "_binding_lines", lambda *a, **k: [])
    monkeypatch.setattr("sys.argv", ["x", "--year", "2026", "--month", "9"])
    rc = m.main()
    return rc, capsys.readouterr().out, written


def test_unknown_trailing_month_is_printed_but_does_not_fail_the_run(monkeypatch, capsys):
    rc, out, written = _run_main(monkeypatch, capsys, unknown_months={7})
    assert rc == 0, "an old month with no P&L row must not turn the monthly run red"
    assert "UNKNOWN" in out and "2026-07" in out
    assert sorted(r["period_month"] for r in written) == [8, 9]


def test_trailing_month_without_a_schedule_does_not_fail_the_run(monkeypatch, capsys):
    rc, out, _ = _run_main(monkeypatch, capsys, unknown_months=set(),
                           no_schedule_months={8})
    assert rc == 0
    assert "2026-08" in out and "NO DEBT SERVICE SCHEDULED" in out


def test_unknown_target_month_still_exits_2(monkeypatch, capsys):
    rc, out, written = _run_main(monkeypatch, capsys, unknown_months={9})
    assert rc == 2
    assert "2026-09" in out and "UNKNOWN" in out
    assert sorted(r["period_month"] for r in written) == [7, 8]


def test_target_month_without_a_schedule_still_exits_2(monkeypatch, capsys):
    rc, _, _ = _run_main(monkeypatch, capsys, unknown_months=set(),
                         no_schedule_months={9})
    assert rc == 2


# ── item 5 ───────────────────────────────────────────────────────────────────

def _bal(d, b, acct="acct-1"):
    return {"as_of_date": d, "balance": b, "account_number": acct}


def test_month_end_balance_is_chosen_by_as_of_date():
    rows = [_bal(date(2026, 8, 25), 100_000.0), _bal(date(2026, 9, 25), 112_000.0),
            _bal(date(2026, 10, 25), 118_000.0)]
    assert pick_month_end_balance(rows, 2026, 9)[0] == 112_000.0
    assert pick_month_end_balance(rows, 2026, 10)[0] == 118_000.0


def test_balance_too_far_from_month_end_is_unknown():
    # only the 25 Aug and 25 Sep reads exist: October has nothing within 7 days
    rows = [_bal(date(2026, 8, 25), 100_000.0), _bal(date(2026, 9, 25), 112_000.0)]
    assert pick_month_end_balance(rows, 2026, 10) is None


def test_row_without_as_of_date_is_never_assumed():
    assert pick_month_end_balance([_bal(None, 5.0)], 2026, 9) is None


def test_bank_delta_october_is_sep_to_oct_not_aug_to_sep(monkeypatch):
    m = _monitor()
    rows = [_bal(date(2026, 8, 25), 100_000.0), _bal(date(2026, 9, 25), 112_000.0),
            _bal(date(2026, 10, 25), 118_000.0)]
    monkeypatch.setattr(m, "get_connection", lambda db: _Conn({"cash_balances": rows}))
    delta, acct = m._bank_balance_delta("Example Solar LLC", 2026, 10)
    assert delta == 6_000.0 and acct == "acct-1"
    # with the October read missing, the month is unknown rather than Aug->Sep
    monkeypatch.setattr(m, "get_connection", lambda db: _Conn({"cash_balances": rows[:2]}))
    delta, reason = m._bank_balance_delta("Example Solar LLC", 2026, 10)
    assert delta is None and "month-end" in reason


def test_bank_delta_entity_does_not_fall_back_to_pnl(monkeypatch):
    m = _monitor()
    monkeypatch.setattr(m, "get_connection",
                        lambda db: _Conn({"monthly_pnl": [{"net_income": 900.0}],
                                          "cash_balances": []}))
    monkeypatch.setattr(m, "_entity_cfg", lambda p: {"cfads_source": "bank_delta"})
    cfads, note = m._month_cfads("Example Solar LLC", 2026, 10, 5_000.0)
    assert cfads is None and "bank_delta unavailable" in note


def test_schema_and_migration_carry_as_of_date():
    sql = (ROOT / "db/schema_postgres.sql").read_text()
    assert "as_of_date     DATE" in sql
    mig = (ROOT / "migrations/office_manager_db/versions/"
           "0017_cash_balances_as_of_date.py").read_text()
    assert "ADD COLUMN IF NOT EXISTS as_of_date" in mig
    fetch = (ROOT / "modules/cash-management/scripts/1-fetch-balances.py").read_text()
    assert "as_of_date" in fetch
