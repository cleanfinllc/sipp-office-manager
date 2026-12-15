"""infra-check schema expectations derive from the canonical DDL.

The hand-written `_SCHEMA` sets drifted in both directions: office_manager
still listed the 14 capital/finance tables that moved to finance_db (so the
check failed on a HEALTHY deploy), finance_db had no check at all, and nine
real office_manager tables — llm_audit_log among them — were never covered.
The sets now come from db/schema/schema_<db>_db.sql, the same files
scripts/verify_migration_state.py checks against.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

spec = importlib.util.spec_from_file_location(
    "run_infra_check", ROOT / "modules" / "infra-check" / "scripts" / "run-infra-check.py")
infra = importlib.util.module_from_spec(spec)
spec.loader.exec_module(infra)


def test_all_five_databases_have_expectations():
    assert set(infra._SCHEMA) == {"om", "ar", "ap", "office_manager", "finance"}
    for key, tables in infra._SCHEMA.items():
        assert tables, f"{key} derived an empty table set"


def test_finance_tables_live_under_finance_not_office_manager():
    finance = infra._SCHEMA["finance"]
    office = infra._SCHEMA["office_manager"]
    for t in ("debt_instruments", "covenants", "dscr_results", "sale_leasebacks",
              "reserve_accounts", "depreciation_schedule", "rec_ledger"):
        assert t in finance, f"{t} missing from finance expectations"
        assert t not in office, f"{t} still expected in office_manager_db (stale)"


def test_previously_uncovered_tables_are_now_checked():
    # llm_audit_log is the table the 0009 gap shipped without — the hand list
    # never knew it existed.
    assert "llm_audit_log" in infra._SCHEMA["office_manager"]


def test_schema_finance_is_registered_and_critical():
    from core.infra_checks import CRITICAL_CHECKS
    declared = {name for name, *_ in infra.CHECKS}
    assert "schema_finance" in declared
    assert "schema_finance" in CRITICAL_CHECKS


# The probe goes through _urlopen_no_redirect (F-2: urllib follows redirects
# silently, which behind IAP turned Google's login page into a false pass), so
# these fakes patch that seam and receive Request objects, not URL strings.

def test_dashboard_check_honors_dashboard_url(monkeypatch):
    probed = []

    class _Resp:
        status = 200

    def fake_open(req, timeout=10):
        probed.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(infra, "_urlopen_no_redirect", fake_open)
    monkeypatch.setenv("DASHBOARD_URL", "https://sipp.example.azurecontainerapps.io")
    monkeypatch.delenv("IAP_CLIENT_ID", raising=False)
    infra.check_dashboard_local()
    assert probed == ["https://sipp.example.azurecontainerapps.io/health"], \
        "DASHBOARD_URL must be the first (and here only) probe target"


def test_dashboard_check_falls_back_without_env(monkeypatch):
    probed = []

    class _Resp:
        status = 200

    def fake_open(req, timeout=10):
        probed.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(infra, "_urlopen_no_redirect", fake_open)
    monkeypatch.delenv("DASHBOARD_URL", raising=False)
    monkeypatch.delenv("IAP_CLIENT_ID", raising=False)
    infra.check_dashboard_local()
    assert probed[0] == "http://dashboard:5050/health"
