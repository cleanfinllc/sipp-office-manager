"""fetch-qbo-costs: exact-key upsert, Gemini-outage handling, reconciliation.

Uses an in-memory sqlite stand-in for invoice_history (the statements under
test are portable: ``?`` placeholders, no Postgres-only syntax). Production
shape: QBO rows have ``invoice_num`` NULL and ``notes = 'QBO txn id qbo:<id>'``;
the old dedup was ``notes LIKE '%qbo:<id>%'``.
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.run_health import RunHealth  # noqa: E402
from core.script_loader import load_script  # noqa: E402

SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "fetch-qbo-costs.py"


@pytest.fixture(scope="module")
def fq():
    return load_script(SCRIPT, "fetch_qbo_costs_ledger_under_test")


@pytest.fixture(autouse=True)
def _fresh_purchase_cache(fq):
    # The three fetchers share one Purchase fetch per run (_fetch_purchases);
    # each test here fakes _qbo_query differently, so none may see another's.
    fq._PURCHASE_CACHE.clear()
    yield
    fq._PURCHASE_CACHE.clear()


DDL = """
CREATE TABLE invoice_history (
    invoice_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_co TEXT NOT NULL, project_short TEXT, vendor_name TEXT NOT NULL,
    invoice_num TEXT, invoice_date TEXT, year INTEGER, amount_usd REAL NOT NULL,
    cost_type TEXT NOT NULL, notes TEXT, source TEXT NOT NULL, pdf_path TEXT,
    qbo_txn_id TEXT, qbo_line_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    UNIQUE(vendor_name, invoice_num, invoice_date)
);
CREATE UNIQUE INDEX ux_invoice_history_qbo
    ON invoice_history (qbo_txn_id, project_co, cost_type, qbo_line_key)
    WHERE qbo_txn_id IS NOT NULL;
"""


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(DDL)
    yield conn
    conn.close()


def rec(txn, amount, project="Alpha Solar LLC", cost_type="Preventative Maintenance",
        date_="2026-03-05", vendor="Heliodyne, Inc."):
    return {"project": project, "vendor": vendor, "txn_date": date_, "amount": amount,
            "cost_type": cost_type, "qbo_txn_id": txn}


def amounts(db):
    return {r["qbo_txn_id"]: r["amount_usd"]
            for r in db.execute("SELECT qbo_txn_id, amount_usd FROM invoice_history")}


# ── item 2: exact key ───────────────────────────────────────────────────────

def test_txn_12_does_not_match_123(fq, db):
    """123 is stored first; 12's LIKE '%qbo:12%' used to match 123's row, so 12 was
    never inserted and 123's amount was overwritten with 12's."""
    fq.upsert_records(db, [rec("123", 500.00)], dry_run=False)
    fq.upsert_records(db, [rec("12", 40.00)], dry_run=False)
    assert amounts(db) == {"123": 500.00, "12": 40.00}


def test_second_run_reports_zero_updated(fq, db):
    batch = [rec("1234", 300.00), rec("123", 500.00), rec("12", 40.00)]
    first = fq.upsert_records(db, batch, dry_run=False)
    second = fq.upsert_records(db, batch, dry_run=False)
    assert first == (3, 0, 0)
    assert second == (0, 0, 3)       # 0 inserted, 0 updated, 3 unchanged
    assert amounts(db) == {"1234": 300.00, "123": 500.00, "12": 40.00}


def test_lines_for_one_llc_in_one_txn_are_summed_not_collided(fq, db):
    """Two Class lines that canonicalise to the same SPV share one key."""
    fq.upsert_records(db, [rec("77", 100.00), rec("77", 25.50)], dry_run=False)
    rows = db.execute("SELECT amount_usd FROM invoice_history").fetchall()
    assert [r["amount_usd"] for r in rows] == [125.50]


def test_amount_change_updates_the_same_row(fq, db):
    fq.upsert_records(db, [rec("12", 40.00)], dry_run=False)
    assert fq.upsert_records(db, [rec("12", 55.00)], dry_run=False) == (0, 1, 0)
    assert db.execute("SELECT COUNT(*) FROM invoice_history").fetchone()[0] == 1


def test_insurance_split_keeps_one_row_per_llc(fq, db):
    batch = [rec("9", 600.00, project=p, cost_type="Insurance") for p in ("A LLC", "B LLC", "C LLC")]
    fq.upsert_records(db, batch, dry_run=False)
    assert db.execute("SELECT COUNT(*) FROM invoice_history").fetchone()[0] == 3
    assert fq.upsert_records(db, batch, dry_run=False) == (0, 0, 3)


# ── item 8: reconciliation ──────────────────────────────────────────────────

def seed(fq, db, n=20):
    fq.upsert_records(db, [rec(str(1000 + i), 100.00 + i) for i in range(n)], dry_run=False)


def test_vanished_transaction_is_voided_not_deleted(fq, db):
    seed(fq, db)
    seen = [rec(str(1000 + i), 100.00 + i) for i in range(20) if i != 3]
    voided, refused = fq.reconcile_voided(
        db, seen, "2021-01-01", "2026-12-31", [fq.COST_TYPE_PM], run_date=date(2026, 11, 9))
    assert (voided, refused) == (1, None)
    row = db.execute("SELECT * FROM invoice_history WHERE qbo_txn_id='1003'").fetchone()
    assert row["status"] == "void" and row["amount_usd"] == 0
    assert "was $103.00" in row["notes"]            # the old amount survives
    assert db.execute("SELECT COUNT(*) FROM invoice_history").fetchone()[0] == 20


def test_a_voided_row_that_reappears_is_reactivated(fq, db):
    seed(fq, db)
    fq.reconcile_voided(db, [rec(str(1000 + i), 100.00 + i) for i in range(20) if i != 3],
                        "2021-01-01", "2026-12-31", [fq.COST_TYPE_PM])
    assert fq.upsert_records(db, [rec("1003", 103.00)], dry_run=False) == (0, 1, 0)
    row = db.execute("SELECT status, amount_usd FROM invoice_history WHERE qbo_txn_id='1003'").fetchone()
    assert (row["status"], row["amount_usd"]) == ("active", 103.00)


def test_empty_fetch_voids_nothing(fq, db):
    seed(fq, db)
    voided, refused = fq.reconcile_voided(db, [], "2021-01-01", "2026-12-31", [fq.COST_TYPE_PM])
    assert voided == 0 and refused
    assert db.execute("SELECT COUNT(*) FROM invoice_history WHERE status='active'").fetchone()[0] == 20


def test_mass_void_is_refused(fq, db):
    """A broken fetch that returns a sliver of the books must not wipe the ledger."""
    seed(fq, db)
    voided, refused = fq.reconcile_voided(
        db, [rec("1000", 100.00)], "2021-01-01", "2026-12-31", [fq.COST_TYPE_PM])
    assert voided == 0 and "refusing to void" in refused
    assert db.execute("SELECT COUNT(*) FROM invoice_history WHERE status='void'").fetchone()[0] == 0


def test_rows_outside_the_window_or_other_sources_are_untouched(fq, db):
    seed(fq, db)
    db.execute("INSERT INTO invoice_history (project_co, vendor_name, invoice_num, invoice_date, "
               "amount_usd, cost_type, source) VALUES ('A LLC','BLE','9225','2026-03-30',280,'Repairs','pdf_scan')")
    db.execute("UPDATE invoice_history SET invoice_date='2019-01-01' WHERE qbo_txn_id='1000'")
    voided, _ = fq.reconcile_voided(
        db, [rec(str(1000 + i), 100.00 + i) for i in range(1, 20)],
        "2021-01-01", "2026-12-31", [fq.COST_TYPE_PM])
    assert voided == 0


# ── credits: recorded, not invented ─────────────────────────────────────────

class _FQ:
    """Stand-in connection for the PM fetch: site_registry + alias table reads."""

    def __init__(self):
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append(sql)
        if "FROM site_registry" in sql and "system_kw_dc" in sql:
            return [{"project_co": "Alpha Solar LLC", "system_kw_dc": 100.0},
                    {"project_co": "Beta Solar LLC", "system_kw_dc": 300.0}]
        if "FROM site_registry" in sql:
            return [{"project_co": "Alpha Solar LLC"}, {"project_co": "Beta Solar LLC"}]
        return []

    def commit(self):
        pass


@pytest.fixture(autouse=True)
def synthetic_vendor_types(fq, monkeypatch):
    """Which vendor is preventive maintenance is tenant CONFIG
    (om-config vendor_type_map); these tests use a synthetic vendor."""
    monkeypatch.setattr(fq, "_vendor_keywords", lambda cost_type: {
        "Preventative Maintenance": ["heliodyne"],
        "Insurance": ["shield insurance"],
        "Accounting / Admin": ["ledger bros"]}.get(cost_type, []))


def _purchase(txn, lines, vendor="Heliodyne, Inc."):
    return {"Id": txn, "TxnDate": "2026-04-02", "TotalAmt": sum(a for _, a in lines),
            "EntityRef": {"name": vendor},
            "Line": [{"DetailType": "AccountBasedExpenseLineDetail", "Amount": a,
                      "AccountBasedExpenseLineDetail": {"ClassRef": {"name": c}}}
                     for c, a in lines]}


def test_credit_line_nets_against_the_charge(fq, monkeypatch):
    monkeypatch.setattr(fq, "_qbo_query", lambda *a, **k: [
        _purchase("501", [("Alpha Solar LLC", 120.00), ("Alpha Solar LLC", -20.00)])])
    monkeypatch.setattr(fq, "_canonical_project_map", lambda: [("alpha solar llc", "Alpha Solar LLC")])
    out = fq.fetch_preventive_maintenance("r", "t", "2026-01-01", "2026-12-31", _FQ(), dry_run=True)
    assert [(r["project"], r["amount"]) for r in out] == [("Alpha Solar LLC", 100.00)]


def test_net_credit_is_recorded_negative(fq, monkeypatch):
    monkeypatch.setattr(fq, "_qbo_query", lambda *a, **k: [
        _purchase("502", [("Alpha Solar LLC", -35.00)])])
    monkeypatch.setattr(fq, "_canonical_project_map", lambda: [("alpha solar llc", "Alpha Solar LLC")])
    out = fq.fetch_preventive_maintenance("r", "t", "2026-01-01", "2026-12-31", _FQ(), dry_run=True)
    assert [(r["project"], r["amount"]) for r in out] == [("Alpha Solar LLC", -35.00)]


# ── item 4: a Gemini outage is not a verdict ────────────────────────────────

def test_classify_reports_unavailable_when_gemini_raises(fq, monkeypatch):
    import core.gemini_helper as gh

    def boom(*a, **k):
        raise RuntimeError("503 UNAVAILABLE")
    monkeypatch.setattr(gh, "call_gemini_json", boom)
    action, proj, *_ = fq.classify_unknown_class("Mystery Class", _FQ())
    assert (action, proj) == ("unavailable", None)


def test_classify_reports_unavailable_on_empty_answer(fq, monkeypatch):
    import core.gemini_helper as gh
    monkeypatch.setattr(gh, "call_gemini_json", lambda *a, **k: None)
    assert fq.classify_unknown_class("Mystery Class", _FQ())[0] == "unavailable"


def test_outage_allocates_for_this_run_and_persists_no_alias(fq, monkeypatch):
    persisted = []
    monkeypatch.setattr(fq, "_persist_alias", lambda *a, **k: persisted.append(a))
    monkeypatch.setattr(fq, "_qbo_query", lambda *a, **k: [_purchase("601", [("Mystery Class", 400.00)])])
    monkeypatch.setattr(fq, "_canonical_project_map", lambda: [])
    monkeypatch.setattr(fq, "classify_unknown_class",
                        lambda *a, **k: ("unavailable", None, None, 0.0, "gemini unavailable"))
    health = RunHealth("t")
    out = fq.fetch_preventive_maintenance("r", "t", "2026-01-01", "2026-12-31", _FQ(),
                                          dry_run=False, health=health)
    assert persisted == []                                   # nothing remembered
    assert sorted(r["project"] for r in out) == ["Alpha Solar LLC", "Beta Solar LLC"]
    assert sum(r["amount"] for r in out) == pytest.approx(400.00)
    assert health.exit_code() == 2                           # and the run says so


def test_real_allocate_verdict_is_still_persisted(fq, monkeypatch):
    persisted = []
    monkeypatch.setattr(fq, "_persist_alias", lambda *a, **k: persisted.append(a))
    monkeypatch.setattr(fq, "_qbo_query", lambda *a, **k: [_purchase("602", [("Holding Co", 400.00)])])
    monkeypatch.setattr(fq, "_canonical_project_map", lambda: [])
    monkeypatch.setattr(fq, "classify_unknown_class",
                        lambda *a, **k: ("allocate", None, None, 0.9, "parent company"))
    fq.fetch_preventive_maintenance("r", "t", "2026-01-01", "2026-12-31", _FQ(), dry_run=False)
    assert len(persisted) == 1 and persisted[0][3] == "allocate"


# ── WS3: a dry run does not write aliases ───────────────────────────────────

def test_dry_run_does_not_persist_the_alias(fq, monkeypatch):
    persisted = []
    monkeypatch.setattr(fq, "_persist_alias", lambda *a, **k: persisted.append(a))
    monkeypatch.setattr(fq, "_qbo_query", lambda *a, **k: [_purchase("603", [("Holding Co", 400.00)])])
    monkeypatch.setattr(fq, "_canonical_project_map", lambda: [])
    monkeypatch.setattr(fq, "classify_unknown_class",
                        lambda *a, **k: ("allocate", None, None, 0.9, "parent company"))
    fq.fetch_preventive_maintenance("r", "t", "2026-01-01", "2026-12-31", _FQ(), dry_run=True)
    assert persisted == []
