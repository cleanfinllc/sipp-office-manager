"""WS11 items 10-12: cash management reads resolved config, never renders an
unfetched LLC as $0.00, parses overdrafts correctly, and does not silently copy
last month's rent forward."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "cash-management" / "scripts"


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── item 10 ──────────────────────────────────────────────────────────────────

def test_cash_scripts_do_not_hand_build_config_paths():
    banned = ("config_root", 'BASE_DIR / "bank-config.json"',
              'BASE_DIR.parent.parent / "config"')
    for f in SCRIPTS.glob("*.py"):
        text = f.read_text(encoding="utf-8")
        for b in banned:
            assert b not in text, f"{f.name} still contains {b!r}"


def test_orchestrator_uses_get_config():
    text = (SCRIPTS / "run-cash-management.py").read_text(encoding="utf-8")
    assert 'get_config("entities")' in text and 'get_config("banks")' in text
    for f in ("2-build-report.py", "3-email-report.py", "fetch-sunwest-balances.py"):
        assert "module_config_path(" in (SCRIPTS / f).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def report():
    pytest.importorskip("openpyxl")
    return _load("2-build-report.py", "_cash_build_report")


def test_unfetched_llc_is_not_fetched_not_zero(report):
    cfg = {"control_account_number": "x1234", "payment_type": "sale_leaseback"}
    row = report.assess_llc_row(None, {"amount": 25_000.0}, cfg)
    assert row["status"] == "? NOT FETCHED"
    assert row["total_avail"] is None and row["surplus"] is None
    # the old code produced total 0.00, surplus -25,000 -> "SHORTFALL"
    assert row["status"] != "✗ SHORTFALL"


def test_operating_none_is_not_fetched(report):
    cfg = {"control_account_number": "xxx"}
    bal = {"operating_balance": None, "control_balance": None}
    assert report.assess_llc_row(bal, {"amount": 100.0}, cfg)["status"] == "? NOT FETCHED"


def test_missing_control_is_unknown_when_account_exists(report):
    cfg = {"control_account_number": "x1234"}
    bal = {"operating_balance": 30_000.0}
    assert report.assess_llc_row(bal, {"amount": 25_000.0}, cfg)["status"] == "? NOT FETCHED"


def test_no_control_account_means_control_is_a_real_zero(report):
    cfg = {"control_account_number": "xxx"}
    row = report.assess_llc_row({"operating_balance": 30_000.0},
                                {"amount": 25_000.0}, cfg)
    assert row["ctrl_bal"] == 0.0 and row["total_avail"] == 30_000.0
    assert row["surplus"] == 5_000.0 and row["status"] == "✓ OK"


def test_real_shortfall_and_low_buffer_still_reported(report):
    cfg = {"control_account_number": "x1"}
    short = report.assess_llc_row({"operating_balance": 10_000.0, "control_balance": 5_000.0},
                                  {"amount": 25_000.0}, cfg)
    assert short["status"] == "✗ SHORTFALL" and short["surplus"] == -10_000.0
    low = report.assess_llc_row({"operating_balance": 20_000.0, "control_balance": 6_000.0},
                                {"amount": 25_000.0}, cfg)
    assert low["status"] == "⚠ LOW BUFFER"


# ── item 11 ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def sunwest():
    return _load("fetch-sunwest-balances.py", "_cash_sunwest")


@pytest.mark.parametrize("text,expected", [
    ("$39,526.03", 39526.03),
    ("-$1,234.56", -1234.56),
    ("($1,234.56)", -1234.56),
    ("1,234.56 CR", -1234.56),
    ("$0.00", 0.0),
])
def test_sunwest_parse_balance_keeps_sign(sunwest, text, expected):
    assert sunwest.parse_balance(text) == expected


@pytest.mark.parametrize("text", ["", "Loading...", "--", "N/A"])
def test_sunwest_unparseable_balance_is_none_not_zero(sunwest, text):
    assert sunwest.parse_balance(text) is None


def test_sunwest_control_account_not_on_page_is_unmatched_not_zero(sunwest):
    cfg = {"llcs": {"Test Solar LLC": {"control_account_number": "x1111",
                                       "operating_account_number": "x2222"}}}
    accounts = [{"mask": "2222", "balance": 5_000.0, "name": "op"}]
    balances, unmatched = sunwest.match_to_llcs(accounts, cfg, ["Test Solar LLC"])
    assert balances == {} and unmatched == ["Test Solar LLC"]


# ── item 12 ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def runner():
    return _load("run-cash-management.py", "_cash_run")


PREV = {"project_co": "Test Solar LLC", "payment_type": "sale_leaseback",
        "amount": 18_250.00, "payee": "Lessor", "due_day": 25, "notes": None}


def test_stepped_rent_is_seeded_from_the_schedule(runner):
    amount, notes, source = runner.plan_fallback_payment(PREV, 18_797.50, "2026-12", "2026-11")
    assert amount == 18_797.50 and source == "schedule"
    assert "was 18,250.00 in 2026-11" in notes


def test_unchanged_schedule_amount_has_no_was_note(runner):
    _, notes, source = runner.plan_fallback_payment(PREV, 18_250.00, "2026-12", "2026-11")
    assert source == "schedule" and "was" not in notes


def test_no_schedule_row_means_carried_and_flagged(runner):
    amount, notes, source = runner.plan_fallback_payment(PREV, None, "2026-12", "2026-11")
    assert amount == 18_250.00 and source == "fallback_from_2026-11"
    assert "CARRIED FORWARD" in notes


def test_schedule_amount_none_when_db_unavailable(runner, monkeypatch):
    monkeypatch.setattr(runner, "_get_db_conn",
                        lambda db: (_ for _ in ()).throw(RuntimeError("down")))
    assert runner._schedule_amount("Test Solar LLC", "2026-12") is None
