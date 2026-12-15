"""A QBO payment goes to the projects of the AP invoices it paid.

An insurance broker bills each LLC its own premium. Paid in cash, those
payments used to be spread over every SPV by kW, because every configured
insurer was (and a payment with no project Class still is). When a payment's
amount is exactly the sum of some of that vendor's AP invoices, the invoices'
billed-to projects decide the split; anything else keeps the kW rule.

Names and amounts are synthetic.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core import om_ap_allocation as alloc  # noqa: E402
from core.om_qbo_payees import same_pdf_vendor, same_vendor  # noqa: E402
from core.script_loader import load_script  # noqa: E402

SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "fetch-qbo-costs.py"

PINE, FAIR, MAPLE = "Pine Hollow Solar LLC", "Fairhaven Solar LLC", "Maplewood Solar LLC"


def _inv(i, amount, project, day="2026-11-25", vendor="Carrow Risk, LLC"):
    return alloc.ApInvoice(id=i, vendor_name=vendor, amount=amount, project=project,
                           invoice_date=date.fromisoformat(day) if day else None)


def _allocator(*invoices):
    return alloc.ApAllocator(list(invoices), same_vendor)


BROKER = (_inv(1, 1200.00, PINE), _inv(2, 300.50, FAIR), _inv(3, 99.50, MAPLE))


# ---------------------------------------------------------------------------
# The matcher
# ---------------------------------------------------------------------------

def test_one_invoice_paid_alone_goes_to_its_project():
    a = _allocator(*BROKER)
    assert a.allocate("Carrow Risk", 300.50, "2026-12-01") == [(FAIR, 300.50, [2])]


def test_a_lump_payment_of_every_invoice_splits_by_invoice():
    a = _allocator(*BROKER)
    got = a.allocate("Carrow Risk", 1600.00, "2026-12-01")
    assert got == [(FAIR, 300.50, [2]), (MAPLE, 99.50, [3]), (PINE, 1200.00, [1])]
    assert round(sum(x for _p, x, _i in got), 2) == 1600.00


def test_a_payment_of_some_invoices_finds_the_subset():
    a = _allocator(*BROKER)
    assert a.allocate("Carrow Risk", 1299.50, "2026-12-01") == [(MAPLE, 99.50, [3]),
                                                               (PINE, 1200.00, [1])]


def test_an_amount_no_subset_makes_is_not_allocated():
    a = _allocator(*BROKER)
    assert a.allocate("Carrow Risk", 1000.00, "2026-12-01") is None
    assert a.used == set() and a.matched == []


def test_an_invoice_pays_once():
    a = _allocator(*BROKER)
    assert a.allocate("Carrow Risk", 300.50, "2026-12-01")
    assert a.allocate("Carrow Risk", 300.50, "2026-12-02") is None


def test_another_vendors_invoices_are_never_used():
    a = _allocator(_inv(9, 300.50, PINE, vendor="Acme Pest"))
    assert a.allocate("Carrow Risk", 300.50, "2026-12-01") is None


def test_the_date_window_bounds_the_match():
    a = _allocator(_inv(1, 500.0, PINE, day="2026-12-20"), _inv(2, 500.0, FAIR, day="2024-01-01"))
    # dated more than a week AFTER the payment, or more than MAX_AGE_DAYS before it
    assert a.allocate("Carrow Risk", 500.0, "2026-12-01") is None
    # an unknown invoice date rules nothing out
    b = _allocator(_inv(3, 500.0, MAPLE, day=None))
    assert b.allocate("Carrow Risk", 500.0, "2026-12-01") == [(MAPLE, 500.0, [3])]


def test_zero_negative_and_unnamed_payments_are_left_alone():
    a = _allocator(*BROKER)
    assert a.allocate("Carrow Risk", 0, "2026-12-01") is None
    assert a.allocate("Carrow Risk", -300.50, "2026-12-01") is None
    assert a.allocate("", 300.50, "2026-12-01") is None


def test_ap_accepted_statuses_mirror_the_ap_module():
    common = load_script(ROOT / "modules" / "ap-checker" / "scripts" / "_common.py",
                         "ap_common_alloc_pin")
    assert alloc.AP_ACCEPTED_STATUSES == common.ACCEPTED_STATUSES


class _ApConn:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def execute(self, sql, params=()):
        self.sql.append((sql, params))
        return self

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_load_skips_rows_whose_billed_to_is_not_a_project():
    conn = _ApConn([
        {"id": 1, "vendor_name": "Carrow Risk, LLC", "amount_due": 1200, "billed_to_llc": "Pine Hollow",
         "invoice_date": "2026-11-25"},
        {"id": 2, "vendor_name": "Carrow Risk, LLC", "amount_due": 50, "billed_to_llc": "Nowhere Inc",
         "invoice_date": "2026-11-25"},
    ])
    invoices, skipped = alloc.load_ap_invoices(conn, {"Pine Hollow": PINE}.get)
    assert [(i.id, i.project, i.amount) for i in invoices] == [(1, PINE, 1200.0)]
    assert skipped == 1
    assert conn.sql[0][1] == alloc.AP_ACCEPTED_STATUSES


def test_an_unreachable_ap_database_keeps_the_kw_rule():
    def boom(_name):
        raise OSError("connection refused")
    a, note = alloc.build_allocator(lambda n: n, same_vendor, get_connection=boom)
    assert a is None and "kW rule kept" in note


# ---------------------------------------------------------------------------
# Wiring into fetch-qbo-costs.py
# ---------------------------------------------------------------------------

@pytest.fixture()
def fq(monkeypatch):
    mod = load_script(SCRIPT, "fetch_qbo_costs_ap_alloc_under_test")
    mod._PURCHASE_CACHE.clear()
    mod._BILL_PAYMENT_CACHE.clear()
    monkeypatch.setattr(mod, "_vendor_keywords", lambda ct: ["carrow risk"] if ct == "Insurance" else [])
    yield mod
    mod._PURCHASE_CACHE.clear()
    mod._BILL_PAYMENT_CACHE.clear()


class _OmConn:
    """site_registry with three SPVs, 60/30/10 by kWDC."""

    def execute(self, sql, params=()):
        if "system_kw_dc" in sql:
            return [{"project_co": PINE, "system_kw_dc": 600},
                    {"project_co": FAIR, "system_kw_dc": 300},
                    {"project_co": MAPLE, "system_kw_dc": 100}]
        return []


def _purchase(txn_id, vendor, total, when="2026-12-01", lines=None):
    return {"Id": txn_id, "TxnDate": when, "TotalAmt": total,
            "EntityRef": {"name": vendor}, "Line": lines or []}


def test_insurance_payments_follow_their_invoices_and_the_rest_spread_by_kw(fq, monkeypatch, capsys):
    monkeypatch.setattr(fq, "_fetch_payments", lambda *a, **k: [
        _purchase("50", "Carrow Risk", 1600.00),          # all three premiums at once
        _purchase("51", "Carrow Risk", 1000.00),          # matches no invoices
    ])
    recs = fq.fetch_insurance_costs("r", "t", "2021-01-01", "2026-12-31", _OmConn(), False,
                                    ap_alloc=_allocator(*BROKER))
    by_txn = {}
    for r in recs:
        by_txn.setdefault(r["qbo_txn_id"], []).append((r["project"], r["amount"], r.get("_ap_ids")))
    assert sorted(by_txn["50"]) == [(FAIR, 300.50, [2]), (MAPLE, 99.50, [3]), (PINE, 1200.00, [1])]
    assert sorted(by_txn["51"]) == [(FAIR, 300.0, None), (MAPLE, 100.0, None), (PINE, 600.0, None)]
    assert {r["cost_type"] for r in recs} == {"Insurance"}
    assert "1 allocated by their AP invoices' projects" in capsys.readouterr().out


def test_insurance_without_an_allocator_is_spread_as_before(fq, monkeypatch):
    monkeypatch.setattr(fq, "_fetch_payments", lambda *a, **k: [_purchase("50", "Carrow Risk", 1000.0)])
    recs = fq.fetch_insurance_costs("r", "t", "2021-01-01", "2026-12-31", _OmConn(), False)
    assert sorted((r["project"], r["amount"]) for r in recs) == [(FAIR, 300.0), (MAPLE, 100.0),
                                                                  (PINE, 600.0)]


def _line(amount, cls=None):
    d = {"AccountRef": {"value": "7", "name": "Repairs & Maintenance"}}
    if cls:
        d["ClassRef"] = {"value": "3", "name": cls}
    return {"Id": "1", "Amount": amount, "DetailType": "AccountBasedExpenseLineDetail",
            "AccountBasedExpenseLineDetail": d}


def test_an_unclassed_line_is_allocated_by_invoice_before_kw(fq, monkeypatch):
    monkeypatch.setattr(fq, "_canonical_project_map", lambda: [("pine hollow", PINE),
                                                               ("fairhaven", FAIR)])
    monkeypatch.setattr(fq, "_learned_aliases", lambda conn: {})
    monkeypatch.setattr(fq, "_learned_allocations", lambda conn: set())
    monkeypatch.setattr(fq, "_kw_shares", lambda conn: {PINE: 0.5, FAIR: 0.5})
    purchases = [
        _purchase("60", "Glint Wash", 400.0, lines=[_line(400.0)]),               # = invoice 7
        _purchase("61", "Glint Wash", 250.0, lines=[_line(250.0, "Fairhaven")]),  # Class wins
        _purchase("62", "Glint Wash", 80.0, lines=[_line(80.0)]),                 # no match: kW
    ]
    ap = _allocator(_inv(7, 400.0, PINE, vendor="Glint Wash Solar"),
                    _inv(8, 250.0, PINE, vendor="Glint Wash Solar"))
    recs = fq._split_by_class(purchases, lambda p, line: "Panel Washing", _OmConn(), True,
                              vendor_llc={}, ap_alloc=ap)
    got = sorted((r["qbo_txn_id"], r["project"], r["amount"], r.get("_ap_ids")) for r in recs)
    assert got == [("60", PINE, 400.0, [7]), ("61", FAIR, 250.0, None),
                   ("62", FAIR, 40.0, None), ("62", PINE, 40.0, None)]
    assert ap.used == {7}          # the Class-booked payment consumed no invoice


def test_the_allocator_honours_a_configured_payee_alias(fq, monkeypatch):
    """The bank feed may name the account a vendor is paid into, not the vendor."""
    monkeypatch.setattr(fq, "_canonical_project_map", lambda: [("pine hollow", PINE)])
    monkeypatch.setattr(fq, "_learned_aliases", lambda conn: {})
    seen = {}

    def fake_build(resolve, same, get_connection=None):
        seen["same"] = same
        return None, "n/a"
    import core.om_ap_allocation as mod
    monkeypatch.setattr(mod, "build_allocator", fake_build)
    cfg = {"paths": {"qbo_pdf_vendor_aliases": {"Carrow Risk": "Northgate Risk Services"}}}
    fq._ap_allocator(_OmConn(), cfg)
    same = seen["same"]
    assert same("Northgate Risk Services, LLC", "Carrow Risk, LLC")
    assert same("Carrow Risk", "Carrow Risk, LLC")
    assert not same("Acme Pest", "Carrow Risk, LLC")
    assert same_pdf_vendor("Carrow Risk, LLC", "Northgate Risk Services",
                           cfg["paths"]["qbo_pdf_vendor_aliases"])


# ---------------------------------------------------------------------------
# Portfolio-wide spreads are shared by the project companies only
# ---------------------------------------------------------------------------

class _RegistryConn:
    """site_registry with two SPVs and a residential portfolio. Applies the
    project-company predicate only when the query states it, so a spread that
    forgets it hands the residential entity a share."""

    ROWS = [{"project_co": PINE, "system_kw_dc": 750, "entity_type": "spv"},
            {"project_co": FAIR, "system_kw_dc": 250, "entity_type": "spv"},
            {"project_co": "Cedar Homes Portfolio", "system_kw_dc": 10,
             "entity_type": "residential_portfolio"}]

    def __init__(self, fq):
        self.predicate = fq.PROJECT_COMPANY_SQL

    def execute(self, sql, params=()):
        rows = self.ROWS
        if self.predicate in sql:
            rows = [r for r in rows if (r["entity_type"] or "spv") == "spv"]
        return [dict(r) for r in rows]


def test_kw_shares_leave_out_a_residential_portfolio(fq):
    shares = fq._kw_shares(_RegistryConn(fq))
    assert shares == {PINE: 0.75, FAIR: 0.25}


def test_insurance_spread_leaves_out_a_residential_portfolio(fq, monkeypatch):
    monkeypatch.setattr(fq, "_fetch_payments", lambda *a, **k: [_purchase("70", "Carrow Risk", 1000.0)])
    recs = fq.fetch_insurance_costs("r", "t", "2021-01-01", "2026-12-31", _RegistryConn(fq), False)
    assert sorted((r["project"], r["amount"]) for r in recs) == [(FAIR, 250.0), (PINE, 750.0)]


def test_accounting_split_leaves_out_a_residential_portfolio(fq, monkeypatch):
    monkeypatch.setattr(fq, "_vendor_keywords",
                        lambda ct: ["ledgerly"] if ct == "Accounting / Admin" else [])
    monkeypatch.setattr(fq, "_fetch_payments", lambda *a, **k: [_purchase("71", "Ledgerly CPAs", 900.0)])
    recs = fq.fetch_accounting_costs("r", "t", "2021-01-01", "2026-12-31", _RegistryConn(fq), False)
    assert sorted((r["project"], r["amount"]) for r in recs) == [(FAIR, 450.0), (PINE, 450.0)]
