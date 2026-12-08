"""WS11 items 6 and 7: reserve requirement follows current rent; stale balances
are UNKNOWN, not "fully funded".

Q1 default: ``requirement.rent_basis`` = "current" (rent_for_date); "step1"
restores the old behaviour.
"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest

from core.finance.leaseback import generate_slb_schedule, rent_for_date
from core.finance.reserves import build_context, evaluate

ROOT = Path(__file__).resolve().parents[2]

STEPPED = {
    "project_co": "Test Solar LLC", "site_label": "Test Solar LLC - North School",
    "start_date": "2022-01-01", "base_rent_monthly": 10_000.0,
    "rent_steps": [{"months": 24, "monthly_payment": 10_000.0},
                   {"months": 24, "monthly_payment": 10_600.0},
                   {"months": 24, "monthly_payment": 11_200.0}],
}


def _spec(**req):
    return {"project_co": "Test Solar LLC", "reserve_name": "lease_reserve",
            "requirement": {"type": "months_of_rent", "months": 3, **req},
            "allocation": {"method": "equal"}}


# ── item 6 ───────────────────────────────────────────────────────────────────

def test_rent_for_date_walks_the_steps():
    assert rent_for_date(STEPPED, date(2022, 1, 15)) == 10_000.0
    assert rent_for_date(STEPPED, date(2023, 12, 31)) == 10_000.0
    assert rent_for_date(STEPPED, date(2024, 1, 1)) == 10_600.0
    assert rent_for_date(STEPPED, date(2026, 11, 10)) == 11_200.0   # month 58


def test_rent_for_date_boundaries():
    assert rent_for_date(STEPPED, date(2021, 6, 1)) == 10_000.0     # before start
    assert rent_for_date(STEPPED, date(2040, 1, 1)) == 11_200.0     # after last step
    assert rent_for_date({"project_co": "x"}, date(2026, 1, 1)) is None


def test_rent_for_date_agrees_with_the_schedule():
    sched = generate_slb_schedule(
        1, 0, 0, start_date=date(2022, 1, 1), rent_steps=STEPPED["rent_steps"])
    for row in sched[::7]:
        assert rent_for_date(STEPPED, row["due_date"]) == row["rent_due"]


def test_escalator_model_matches_generated_schedule():
    lease = {"base_rent_monthly": 5_000.0, "rent_escalator_pct": 2.0,
             "start_date": "2024-03-01"}
    sched = generate_slb_schedule(1, 5_000.0, 60, date(2024, 3, 1),
                                  rent_escalator_pct=2.0)
    for row in sched:
        assert rent_for_date(lease, row["due_date"]) == row["rent_due"]


def test_requirement_uses_current_rent_by_default():
    ctx = build_context(_spec(), [STEPPED], as_of=date(2026, 11, 10))
    res = evaluate(_spec(), None, ctx)
    # 3 x 11,200 current, not 3 x 10,000 step-1
    assert res["total_required"] == 33_600.0


def test_step1_basis_is_available_behind_config():
    spec = _spec(rent_basis="step1")
    res = evaluate(spec, None, build_context(spec, [STEPPED], as_of=date(2026, 11, 10)))
    assert res["total_required"] == 30_000.0


def test_invalid_rent_basis_raises():
    spec = _spec(rent_basis="whatever")
    with pytest.raises(ValueError, match="rent_basis"):
        evaluate(spec, None, build_context(spec, [STEPPED], as_of=date(2026, 1, 1)))


# ── item 7 ───────────────────────────────────────────────────────────────────

def _mgr():
    spec = importlib.util.spec_from_file_location(
        "run_reserve_manager",
        ROOT / "modules/reserve-manager/scripts/run_reserve_manager.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class _Conn:
    def __init__(self, row=None):
        self.row, self.sql = row, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.sql.append((sql, params))
        return self

    def fetchone(self):
        return self.row

    def close(self):
        pass


def _cash_spec(**acct):
    return {"project_co": "Test Solar LLC", "account": {
        "provider": "cash_balances", "account_ref": "3376", **acct}}


def test_four_month_old_balance_is_unknown(monkeypatch):
    m = _mgr()
    row = {"balance": 83_755.55, "account_number": "x3376", "month": "2026-07",
           "fetched_at": "2026-07-25 08:00:00", "as_of_date": date(2026, 7, 25)}
    monkeypatch.setattr(m, "get_connection", lambda db: _Conn(row))
    bal, source, as_of = m.resolve_balance(_cash_spec(), date(2026, 11, 10))
    assert bal is None and "108 days old" in source and as_of == date(2026, 7, 25)


def test_fresh_balance_is_accepted(monkeypatch):
    m = _mgr()
    row = {"balance": 83_755.55, "account_number": "x3376", "month": "2026-11",
           "fetched_at": "2026-10-25 08:00:00", "as_of_date": date(2026, 10, 25)}
    monkeypatch.setattr(m, "get_connection", lambda db: _Conn(row))
    bal, _, as_of = m.resolve_balance(_cash_spec(), date(2026, 11, 10))
    assert bal == 83_755.55 and as_of == date(2026, 10, 25)


def test_max_age_days_is_configurable(monkeypatch):
    m = _mgr()
    row = {"balance": 1.0, "account_number": "x3376", "month": "m",
           "fetched_at": "2026-10-25 08:00:00", "as_of_date": date(2026, 10, 25)}
    monkeypatch.setattr(m, "get_connection", lambda db: _Conn(row))
    assert m.resolve_balance(_cash_spec(max_age_days=5), date(2026, 11, 10))[0] is None


def test_manual_balance_without_date_is_unknown():
    m = _mgr()
    spec = {"project_co": "x", "account": {"provider": "manual",
            "manual_balance": {"amount": 5000}}}
    assert m.resolve_balance(spec, date(2026, 11, 10))[0] is None


def test_manual_balance_with_old_date_is_unknown():
    m = _mgr()
    spec = {"project_co": "x", "account": {"provider": "manual",
            "manual_balance": {"amount": 5000, "as_of": "2026-01-02"}}}
    assert m.resolve_balance(spec, date(2026, 11, 10))[0] is None


def test_unknown_balance_nulls_current_balance():
    m = _mgr()
    conn = _Conn()
    n = m.null_unknown_reserves("Test Solar LLC", "lease_reserve", ["North School"], conn)
    assert n == 1
    sql, params = conn.sql[0]
    assert "current_balance = NULL" in sql
    assert params == ("Test Solar LLC", "lease_reserve_North School")


def test_clear_commits_when_the_function_opens_its_own_connection(monkeypatch):
    """Passing a conn (above) cannot see this: opened here and closed without a
    commit, Postgres rolled the UPDATE back while the run printed "cleared"."""
    m = _mgr()
    events = []

    class Own:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, *a):
            # what db.connection's wrapper does
            (self.commit if exc_type is None else self.rollback)()
            self.close()

        def execute(self, sql, params=()):
            events.append("execute")

        def commit(self):
            events.append("commit")

        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")

    opened = []
    monkeypatch.setattr(m, "get_connection", lambda db: opened.append(db) or Own())
    assert m.null_unknown_reserves("Test Solar LLC", "lease_reserve", ["A", "B"]) == 2
    assert opened == ["finance"]
    assert events == ["execute", "execute", "commit", "close"]


def test_main_exits_2_and_clears_when_balance_unknown(monkeypatch, capsys):
    m = _mgr()
    spec = {**_spec(), "account": {"provider": "manual", "manual_balance": {}}}
    from core import config_loader
    monkeypatch.setattr(config_loader, "get_config",
                        lambda name: {"reserves": [spec]} if name == "reserves"
                        else {"leases": [STEPPED]})
    conn = _Conn()
    monkeypatch.setattr(m, "get_connection", lambda db: conn)
    monkeypatch.setattr("sys.argv", ["x"])
    assert m.main() == 2
    assert any("current_balance = NULL" in q for q, _ in conn.sql)
    assert "UNKNOWN" in capsys.readouterr().out
