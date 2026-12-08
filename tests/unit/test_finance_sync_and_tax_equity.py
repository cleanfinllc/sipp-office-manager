"""WS11 items 13-15: tax equity refuses placeholders, one sale-leaseback key,
sync_debt keys that do not collapse tranches."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


from core.finance.tax_equity import (compute_annual_allocations, partnership_year,
                                     required_inputs_missing)

ROOT = Path(__file__).resolve().parents[2]


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class _Res:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row

    def fetchall(self):
        return [] if self.row is None else [self.row]


class _Conn:
    """Records SQL; ``answers`` maps a SQL fragment to the row fetchone returns."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.sql = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass

    def execute(self, sql, params=()):
        self.sql.append((" ".join(sql.split()), params))
        for frag, row in self.answers.items():
            if frag in sql:
                return _Res(row)
        if "RETURNING slb_id" in sql:
            return _Res({"slb_id": 900})
        if "RETURNING id" in sql:
            return _Res({"id": 500 + len(self.sql)})
        return _Res(None)

    def statements(self, prefix):
        return [(s, p) for s, p in self.sql if s.startswith(prefix)]


# ── item 13 ──────────────────────────────────────────────────────────────────

P = {"project_co": "Test Solar LLC", "pre_flip_sponsor_pct": 1, "itc_pct": 30,
     "asset_basis": 1_000_000.0, "placed_in_service_date": "2022-09-30",
     "annual_cash_flow_estimate": 90_000.0, "annual_tax_income_estimate": 60_000.0}


def test_partnership_year_is_derived_from_placed_in_service():
    assert partnership_year(P, 2022) == 1
    assert partnership_year(P, 2026) == 5
    assert partnership_year(P, 2021) is None
    assert partnership_year({}, 2026) is None


def test_calendar_year_gives_zero_itc_partnership_year_gives_itc_and_macrs():
    old = compute_annual_allocations(P, 90_000.0, 60_000.0, 2022)     # the old call
    assert old["itc_allocated"] == 0 and old["macrs_depreciation"] == 0
    y1 = compute_annual_allocations(P, 90_000.0, 60_000.0, partnership_year(P, 2022))
    assert y1["itc_allocated"] == 297_000.0           # 1,000,000 x 30% x 99%
    assert y1["macrs_depreciation"] == 200_000.0      # 20% year-1 MACRS
    y2 = compute_annual_allocations(P, 90_000.0, 60_000.0, partnership_year(P, 2023))
    assert y2["itc_allocated"] == 0 and y2["macrs_depreciation"] == 320_000.0


def test_required_inputs_are_named_not_defaulted():
    assert required_inputs_missing(P) == []
    assert required_inputs_missing({"project_co": "x"}) == [
        "annual_cash_flow_estimate", "annual_tax_income_estimate",
        "asset_basis", "placed_in_service_date"]
    assert "annual_cash_flow_estimate" not in required_inputs_missing(
        {**P, "annual_cash_flow_estimate": 0.0})        # a real zero is an input


def _run_agent(monkeypatch, tmp_path, partnerships, capsys):
    mod = _load("modules/tax-equity/scripts/run_tax_equity.py", "_te_agent")
    cfg = tmp_path / "tax-equity.json"
    cfg.write_text(json.dumps({"partnerships": partnerships}))
    import core.config_loader as cl
    monkeypatch.setattr(cl, "config_path", lambda name: cfg)
    conn = _Conn({"FROM tax_equity_partnerships": {"partnership_id": 7}})
    monkeypatch.setattr(mod, "get_connection", lambda db: conn)
    monkeypatch.setattr("sys.argv", ["x", "--year", "2026"])
    rc = mod.main()
    return rc, conn, capsys.readouterr().out


def test_agent_refuses_placeholder_and_exits_2(monkeypatch, tmp_path, capsys):
    rc, conn, out = _run_agent(monkeypatch, tmp_path,
                               [{"project_co": "Test Solar LLC", "investor_share_pct": 99}],
                               capsys)
    assert rc == 2 and "[REFUSED]" in out
    assert not conn.statements("INSERT INTO te_allocations")
    assert not conn.statements("INSERT INTO tax_equity_partnerships")
    # the old defaults must be gone from the source
    src = (ROOT / "modules/tax-equity/scripts/run_tax_equity.py").read_text()
    assert "100000" not in src and "80000" not in src


def test_agent_writes_real_allocation_by_partnership_year(monkeypatch, tmp_path, capsys):
    rc, conn, out = _run_agent(monkeypatch, tmp_path, [dict(P)], capsys)
    assert rc == 0, out
    (sql, params), = conn.statements("INSERT INTO te_allocations")
    # (partnership_id, period_year, period_month, cash_sp, cash_te, tax_sp, tax_te, itc, macrs)
    assert params[0] == 7 and params[1] == 2026 and params[2] == 0
    assert params[3] == 900.0 and params[4] == 89_100.0
    assert params[7] == 0.0 and params[8] == 0.0 + round(1_000_000 * 0.1152, 2)  # year 5
    assert "itc_allocated=EXCLUDED.itc_allocated" in sql       # a real upsert


def test_agent_refuses_a_missing_partnership_row(monkeypatch, tmp_path, capsys):
    mod = _load("modules/tax-equity/scripts/run_tax_equity.py", "_te_agent2")
    cfg = tmp_path / "t.json"
    cfg.write_text(json.dumps({"partnerships": [dict(P)]}))
    import core.config_loader as cl
    monkeypatch.setattr(cl, "config_path", lambda name: cfg)
    monkeypatch.setattr(mod, "get_connection", lambda db: _Conn())
    monkeypatch.setattr("sys.argv", ["x", "--year", "2026"])
    assert mod.main() == 2
    assert "run scripts/sync_finance_terms.py" in capsys.readouterr().out


def test_sync_tax_equity_is_an_upsert_not_delete_insert(monkeypatch):
    sync = _load("scripts/sync_finance_terms.py", "_sync_te")
    monkeypatch.setattr(sync, "_cfg", lambda name, key: [
        {"project_co": "Test Solar LLC", "investor_name": "Fund LP",
         "target_flip_date": "2027-10-01", "investor_share_pct": 99,
         "sponsor_share_pct": 1, "itc_pct": 30}])
    conn = _Conn()
    import db.connection as dbc
    monkeypatch.setattr(dbc, "get_connection", lambda db: conn)
    sync.sync_tax_equity(False)
    assert not conn.statements("DELETE FROM tax_equity_partnerships")
    (sql, _), = conn.statements("INSERT INTO tax_equity_partnerships")
    assert "ON CONFLICT (project_co) DO UPDATE" in sql


# ── item 14 ──────────────────────────────────────────────────────────────────

LEASE = {"id": "slb_test_1", "type": "sale_leaseback", "project_co": "Test Solar LLC",
         "site_label": "Test Solar LLC - North", "lessor": "Example Bank",
         "sale_price": 1_000_000.0, "base_rent_monthly": 5_000.0, "term_years": 10.0,
         "start_date": "2022-01-01"}


def _sync_leases(monkeypatch, answers):
    sync = _load("scripts/sync_finance_terms.py", "_sync_slb")
    monkeypatch.setattr(sync, "_cfg", lambda name, key: [dict(LEASE)])
    conn = _Conn(answers)
    import db.connection as dbc
    monkeypatch.setattr(dbc, "get_connection", lambda db: conn)
    sync.sync_leases(False)
    return conn


def test_sync_and_agent_share_one_key_ext_id(monkeypatch):
    agent_src = (ROOT / "modules/sale-leaseback/scripts/run_sale_leaseback.py").read_text()
    assert "WHERE ext_id = ?" in agent_src                     # the agent's key
    # existing row found by ext_id -> updated in place, never replaced
    conn = _sync_leases(monkeypatch, {"WHERE ext_id = %s": {"slb_id": 41, "site_label": "x"}})
    assert not conn.statements("DELETE FROM sale_leasebacks")
    assert not conn.statements("INSERT INTO sale_leasebacks")
    (sql, params), = conn.statements("UPDATE sale_leasebacks")
    assert params[0] == "slb_test_1" and params[-1] == 41


def test_sync_adopts_a_legacy_row_without_ext_id(monkeypatch):
    conn = _sync_leases(monkeypatch, {"AND ext_id IS NULL": {"slb_id": 17, "site_label": None}})
    assert not conn.statements("INSERT INTO sale_leasebacks")   # no second row
    (sql, params), = conn.statements("UPDATE sale_leasebacks")
    assert "ext_id = COALESCE(%s, ext_id)" in sql and params[0] == "slb_test_1"


def test_sync_inserts_with_ext_id_when_the_lease_is_new(monkeypatch):
    conn = _sync_leases(monkeypatch, {})
    (sql, params), = conn.statements("INSERT INTO sale_leasebacks")
    assert sql.startswith("INSERT INTO sale_leasebacks (ext_id,")
    assert params[0] == "slb_test_1"


# ── item 15 ──────────────────────────────────────────────────────────────────

def _debt(monkeypatch, instruments):
    sync = _load("scripts/sync_finance_terms.py", "_sync_debt")
    sync.MISSING_CONFIGS.clear()
    monkeypatch.setattr(sync, "_cfg", lambda name, key: instruments)
    conn = _Conn()
    import db.connection as dbc
    monkeypatch.setattr(dbc, "get_connection", lambda db: conn)
    sync.sync_debt(False)
    return sync, conn


def _loan(**kw):
    base = {"id": "d1", "project_co": "Test Solar LLC", "lender": "Example Bank",
            "name": "Term A", "principal": 120_000.0, "rate_pct": 6.0, "term_years": 1,
            "start_date": "2026-01-01"}
    return {**base, **kw}


def test_zero_percent_note_is_synced_not_skipped(monkeypatch):
    _, conn = _debt(monkeypatch, [_loan(rate_pct=0.0)])
    assert conn.statements("INSERT INTO debt_instruments")
    sched = [p for s, p in conn.sql if s.startswith("INSERT INTO debt_schedule")]
    assert len(sched) == 12 and sched[0][3] == 10_000.0 and sched[0][4] == 0.0


def test_two_tranches_from_one_lender_do_not_collapse(monkeypatch):
    _, conn = _debt(monkeypatch, [_loan(id="a", name="Term A"),
                                  _loan(id="b", name="Term B")])
    deletes = conn.statements("DELETE FROM debt_instruments")
    assert [p[2] for _, p in deletes] == ["Term A", "Term B"]
    assert all("facility_type = %s" in s for s, _ in deletes)
    assert len(conn.statements("INSERT INTO debt_instruments")) == 2


def test_indistinguishable_tranches_are_refused(monkeypatch):
    sync, conn = _debt(monkeypatch, [_loan(id="a"), _loan(id="b")])
    assert not conn.statements("INSERT INTO debt_instruments")
    assert any("share (project_co, lender, name)" in m for m in sync.MISSING_CONFIGS)


def test_template_key_matches_what_the_code_reads():
    tpl = json.loads((ROOT / "config/debt.json").read_text())
    assert "instruments" in tpl and "loans" not in tpl
