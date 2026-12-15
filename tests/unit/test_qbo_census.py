"""fetch-qbo-costs --census: a read-only picture of how the book is recorded.

The cost fetch reads Purchase only; a vendor paid as Bill + BillPayment is
invisible to it. The census measures that before any Bill support is built.
Fixtures follow QBO's entity shapes (Purchase.EntityRef, Bill.VendorRef,
BillPayment.Line[].LinkedTxn, line DetailType / AccountRef / ClassRef) and use
synthetic vendor names.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.script_loader import load_script  # noqa: E402

SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "fetch-qbo-costs.py"


@pytest.fixture(scope="module")
def fq():
    return load_script(SCRIPT, "fetch_qbo_costs_census_under_test")


def _line(amount, account, cls=None, detail="AccountBasedExpenseLineDetail"):
    d = {"AccountRef": {"value": "7", "name": account}}
    if cls:
        d["ClassRef"] = {"value": "3", "name": cls}
    return {"Id": "1", "Amount": amount, "DetailType": detail, detail: d}


ENTITIES = {
    "Purchase": [
        {"Id": "11", "TxnDate": "2024-03-01", "TotalAmt": 500.0,
         "EntityRef": {"name": "Heliodyne O&M"},
         "Line": [_line(500.0, "Repairs & Maintenance", "Pine Hollow")]},
    ],
    "Bill": [
        {"Id": "21", "TxnDate": "2025-06-01", "TotalAmt": 1200.0,
         "VendorRef": {"name": "Heliodyne O&M"},
         "Line": [_line(700.0, "Repairs & Maintenance", "Pine Hollow"),
                  _line(500.0, "Repairs & Maintenance", "Fairhaven"),
                  {"Id": "9", "Amount": 1200.0, "DetailType": "SubTotalLineDetail"}]},
        {"Id": "22", "TxnDate": "2026-02-01", "TotalAmt": 3000.0,
         "VendorRef": {"name": "Maplewood Mutual Insurance"},
         "Line": [_line(3000.0, "Insurance Expense")]},
    ],
    "BillPayment": [
        {"Id": "31", "TxnDate": "2025-07-15", "TotalAmt": 1200.0,
         "VendorRef": {"name": "Heliodyne O&M"},
         "Line": [{"Amount": 1200.0, "LinkedTxn": [{"TxnId": "21", "TxnType": "Bill"}]}]},
    ],
    "VendorCredit": [],
    "JournalEntry": [{"Id": "41", "TxnDate": "2025-12-31", "Line": []}],
}

KEYWORDS = {"Preventative Maintenance": ["heliodyne"],
            "Insurance": ["maplewood mutual"],
            "Accounting / Admin": []}


def test_counts_each_type_per_year(fq):
    s = fq.census_summary(ENTITIES, KEYWORDS)
    assert s["by_year"]["Bill"] == {"2025": 1, "2026": 1}
    assert s["by_year"]["Purchase"] == {"2024": 1}
    assert s["by_year"]["VendorCredit"] == {}
    assert s["by_year"]["JournalEntry"] == {"2025": 1}


def test_pairs_sum_expense_lines_and_skip_subtotals(fq):
    s = fq.census_summary(ENTITIES, KEYWORDS)
    bill_pairs = {(p["vendor"], p["account"]): p for p in s["pairs"]["Bill"]}
    helio = bill_pairs[("Heliodyne O&M", "Repairs & Maintenance")]
    assert helio["lines"] == 2 and helio["total"] == 1200.0  # SubTotal line not counted
    assert s["pairs"]["Bill"][0]["vendor"] == "Maplewood Mutual Insurance"  # largest first


def test_shows_where_a_cost_types_money_moves(fq):
    """The question the census exists to answer: Purchase, or Bill + BillPayment?"""
    s = fq.census_summary(ENTITIES, KEYWORDS)
    pm = s["by_cost_type"]["Preventative Maintenance"]
    assert pm["Purchase"] == {"count": 1, "total": 500.0, "newest": "2024-03-01"}
    assert pm["BillPayment"] == {"count": 1, "total": 1200.0, "newest": "2025-07-15"}
    ins = s["by_cost_type"]["Insurance"]
    assert ins["Purchase"]["count"] == 0 and ins["Bill"]["newest"] == "2026-02-01"
    assert s["by_cost_type"]["Accounting / Admin"]["Bill"]["count"] == 0


def test_census_writes_nothing(fq, monkeypatch):
    """Read-only by construction: run_census never touches a DB connection."""
    monkeypatch.setattr(fq, "_qbo_query", lambda realm, tok, sql: ENTITIES[sql.split()[3]])
    import core.om_vendor_types as ovt
    monkeypatch.setattr(ovt, "vendor_keywords", lambda cfg, ct: KEYWORDS[ct])
    s = fq.run_census("realm", "token", "2023-01-01", config={})
    assert s["by_cost_type"]["Preventative Maintenance"]["BillPayment"]["count"] == 1
    import inspect
    src = inspect.getsource(fq.run_census) + inspect.getsource(fq.census_summary)
    for forbidden in ("conn", "execute(", "INSERT", "UPDATE", "DELETE", "commit"):
        assert forbidden not in src, forbidden
