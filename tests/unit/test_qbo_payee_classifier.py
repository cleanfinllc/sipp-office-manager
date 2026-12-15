"""QBO payees classified per (vendor, expense account) pair; Bill payments on a
cash basis; one cost source per vendor.

The cost fetch used to know only the vendors om-config names. A panel-washing
contractor nobody mapped was paid tens of thousands through QuickBooks and
never reached the O&M report, and its few scanned PDF invoices were the only
trace. These pin the rules that replace that:

* the model SCREENS a pair; a person's verdict outranks it; a configured
  vendor type names the type of a pair the model screened IN, never pulls in
  one it screened OUT; below the confidence floor nothing is counted;
* a model outage is "unavailable" — nothing stored, the run DEGRADED;
* a BillPayment is dated when the money left and split over the paid Bill's
  lines, once;
* a vendor QuickBooks supplies has its scanned PDF rows superseded, not summed.

Vendor names are synthetic.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core import om_qbo_payees as pay  # noqa: E402
from core.script_loader import load_script  # noqa: E402

SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "fetch-qbo-costs.py"
COST_TYPES = ["O&M / Service", "Panel Washing", "Vegetation / Pest Control",
              "Preventative Maintenance", "Insurance", "Accounting / Admin"]


@pytest.fixture()
def fq():
    mod = load_script(SCRIPT, "fetch_qbo_costs_payee_under_test")
    mod._PURCHASE_CACHE.clear()
    mod._BILL_PAYMENT_CACHE.clear()
    yield mod
    mod._PURCHASE_CACHE.clear()
    mod._BILL_PAYMENT_CACHE.clear()


def _line(amount, account, cls=None, memo=""):
    d = {"AccountRef": {"value": "7", "name": account}}
    if cls:
        d["ClassRef"] = {"value": "3", "name": cls}
    return {"Id": "1", "Amount": amount, "Description": memo,
            "DetailType": "AccountBasedExpenseLineDetail", "AccountBasedExpenseLineDetail": d}


def _purchase(txn_id, vendor, lines, when="2026-06-12"):
    return {"Id": txn_id, "TxnDate": when, "TotalAmt": sum(l["Amount"] for l in lines),
            "EntityRef": {"name": vendor}, "Line": lines}


# ── vendor identity ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("a, b, same", [
    ("Glint Wash Solar", "DG Glint Wash Solar", True),       # folder prefix
    ("Glint Wash Solar, LLC", "glint wash solar", True),     # legal form, case
    ("Payments Shield Guard", "Shield Guard Inc", True),
    ("BZ", "BZ Volt Works", False),                          # too short to contain
    ("Wash", "Glint Wash Solar", False),
    ("Glint Wash Solar", "Glint Mow", False),
    ("", "Glint Wash Solar", False),
    ("BZ Volt", "B-Z Volt  Company", True),                   # punctuation splits a token
    ("B-Z Volt Works", "BZ Volt", True),
    ("BZ Volt", "B-Z Watt", False),
    ("AB", "A-B Volt", False),                               # still too short
])
def test_same_vendor(a, b, same):
    assert pay.same_vendor(a, b) is same


# ── who decides ────────────────────────────────────────────────────────────

def test_a_human_verdict_wins_over_config_and_model():
    human = {"decided_by": "human", "status": "accepted", "cost_type": "O&M / Service"}
    assert pay.resolve(human, "Panel Washing") == "O&M / Service"
    assert pay.resolve({**human, "cost_type": pay.NOT_OM}, "Panel Washing") is None


def test_config_names_the_type_only_of_a_pair_the_model_screened_in():
    om = {"decided_by": "llm", "status": "accepted", "cost_type": "O&M / Service"}
    assert pay.resolve(om, "Panel Washing") == "Panel Washing"
    assert pay.resolve(om, None) == "O&M / Service"
    out = {"decided_by": "llm", "status": "accepted", "cost_type": pay.NOT_OM}
    assert pay.resolve(out, "Vegetation / Pest Control") is None   # a distribution to a vendor-named payee


def test_review_and_unclassified_pairs_are_not_counted():
    assert pay.resolve({"decided_by": "llm", "status": "review",
                        "cost_type": "Panel Washing"}, None) is None
    assert pay.resolve(None, "Panel Washing") is None


# ── the model call ─────────────────────────────────────────────────────────

PAIRS = [{"vendor": f"V{i}", "account": "Repairs", "lines": 1, "total": 10.0} for i in range(5)]


def test_batches_and_confidence_floor():
    seen = []

    def ask(batch):
        seen.append(len(batch))
        return {"items": [{"i": i, "cost_type": "Panel Washing",
                           "confidence": 0.9 if i == 1 else 0.6, "reason": "r"}
                          for i in range(1, len(batch) + 1)]}

    verdicts, unavailable = pay.classify_pairs(PAIRS, COST_TYPES, ask, batch_size=2)
    assert seen == [2, 2, 1] and unavailable == []
    assert [v["status"] for v in verdicts] == ["accepted", "review", "accepted", "review", "accepted"]


def test_an_invented_type_or_a_skipped_item_is_unavailable_not_guessed():
    def ask(batch):
        return [{"i": 1, "cost_type": "Snow Removal", "confidence": 0.99},   # bare list shape
                {"i": 2, "cost_type": "not_om", "confidence": 0.99}]
    verdicts, unavailable = pay.classify_pairs(PAIRS[:3], COST_TYPES, ask)
    assert [v["vendor"] for v in verdicts] == ["V1"]
    assert [p["vendor"] for p in unavailable] == ["V0", "V2"]


@pytest.mark.parametrize("ask", [lambda b: None, lambda b: 1 / 0])
def test_an_outage_classifies_nothing(ask):
    verdicts, unavailable = pay.classify_pairs(PAIRS, COST_TYPES, ask)
    assert verdicts == [] and len(unavailable) == len(PAIRS)


# ── bill payments, cash basis ──────────────────────────────────────────────

def test_a_bill_payment_is_dated_when_paid_and_split_over_the_bill(fq):
    bill = {"Id": "21", "TxnDate": "2026-01-05", "VendorRef": {"name": "Glint Wash Solar"},
            "Line": [_line(700.0, "Cleaning", "Pine Hollow"), _line(300.0, "Cleaning", "Fairhaven"),
                     {"Id": "9", "Amount": 1000.0, "DetailType": "SubTotalLineDetail"}]}
    bp = {"Id": "31", "TxnDate": "2026-02-10", "VendorRef": {"name": "Glint Wash Solar"},
          "Line": [{"Amount": 333.33, "LinkedTxn": [{"TxnId": "21", "TxnType": "Bill"}]}]}
    out, unresolved = fq.bill_payments_as_purchases([bp], [bill])
    assert unresolved == []
    (rec,) = out
    assert rec["Id"] == "BP31-B21" and rec["TxnDate"] == "2026-02-10"
    assert [l["Amount"] for l in rec["Line"]] == [233.33, 100.0]
    assert round(sum(l["Amount"] for l in rec["Line"]), 2) == 333.33
    assert rec["Line"][0]["AccountBasedExpenseLineDetail"]["ClassRef"]["name"] == "Pine Hollow"


def test_a_payment_for_an_unknown_bill_is_reported(fq):
    bp = {"Id": "32", "TxnDate": "2026-02-10",
          "Line": [{"Amount": 50.0, "LinkedTxn": [{"TxnId": "99", "TxnType": "Bill"}]}]}
    out, unresolved = fq.bill_payments_as_purchases([bp], [])
    assert out == [] and unresolved == ["BillPayment 32 -> Bill 99"]


def test_a_bill_payment_the_bank_feed_recorded_is_counted_once(fq):
    """Payments go out by bank bill pay; the bank feed's Purchase is the record.
    A Bill + BillPayment entered in QBO for the same money is dropped."""
    bp = [{"Id": "BP40-B21", "TxnDate": "2026-09-10", "TotalAmt": 600.0,
           "EntityRef": {"name": "Ledgerwise Accounting"}, "Line": []},
          {"Id": "BP40-B22", "TxnDate": "2026-09-10", "TotalAmt": 400.0,
           "EntityRef": {"name": "Ledgerwise Accounting"}, "Line": []},
          {"Id": "BP41-B23", "TxnDate": "2026-09-10", "TotalAmt": 250.0,
           "EntityRef": {"name": "Ledgerwise Accounting"}, "Line": []}]
    purchases = [{"Id": "777", "TxnDate": "2026-09-11", "TotalAmt": 1000.0,
                  "EntityRef": {"name": "Ledgerwise Accounting, LLC"}},
                 # same amount, different vendor: not the same payment
                 {"Id": "778", "TxnDate": "2026-09-11", "TotalAmt": 250.0,
                  "EntityRef": {"name": "Acme Pest"}}]
    kept, dropped = fq.drop_bank_recorded(bp, purchases)
    assert [r["Id"] for r in kept] == ["BP41-B23"]
    assert dropped == ["BP40 (= Purchase 777)"]


def test_a_bank_record_outside_the_window_is_a_different_payment(fq):
    bp = [{"Id": "BP50-B1", "TxnDate": "2026-09-10", "TotalAmt": 500.0,
           "EntityRef": {"name": "Glint Wash Solar"}, "Line": []}]
    purchases = [{"Id": "9", "TxnDate": "2026-10-10", "TotalAmt": 500.0,
                  "EntityRef": {"name": "Glint Wash Solar"}}]
    kept, dropped = fq.drop_bank_recorded(bp, purchases)
    assert kept == bp and dropped == []


# ── the classified fetch ───────────────────────────────────────────────────

class _Health:
    def __init__(self):
        self.reasons = []

    def degraded(self, reason):
        self.reasons.append(reason)


class _Conn:
    def execute(self, sql, *a):
        return _Rows([])

    def commit(self):
        pass


class _Rows(list):
    def fetchall(self):
        return list(self)


CONFIG = {"paths": {"cost_types": COST_TYPES, "vendor_type_map": {
    "shield insurance": "Insurance", "glint wash": "Panel Washing"}}}


@pytest.fixture()
def wired(fq, monkeypatch):
    payments = [
        _purchase("1", "Glint Wash Solar", [_line(300.0, "Janitorial & Cleaning", "Pine Hollow"),
                                            _line(1000.0, "Partner Distributions")]),
        _purchase("2", "Shield Insurance", [_line(900.0, "Insurance")]),
        _purchase("3", "Bramble Electric", [_line(450.0, "Repairs & Maintenance", "Pine Hollow")]),
    ]
    monkeypatch.setattr(fq, "_fetch_payments", lambda *a, **k: payments)
    monkeypatch.setattr(fq, "_canonical_project_map", lambda: [("pine hollow", "Pine Hollow Solar LLC")])
    monkeypatch.setattr(fq, "_learned_aliases", lambda conn: {})
    monkeypatch.setattr(fq, "_learned_allocations", lambda conn: set())
    monkeypatch.setattr(fq, "_kw_shares", lambda conn: {})
    monkeypatch.setattr(pay, "load_verdicts", lambda conn: {})
    return fq


def _answers(table):
    asked = []

    def ask(batch):
        asked.extend((p["vendor"], p["account"]) for p in batch)
        return {"items": [{"i": i, **table[(p["vendor"], p["account"])]}
                          for i, p in enumerate(batch, start=1)]}
    return ask, asked


def test_classified_payees_reach_the_ledger_by_class(wired):
    ask, asked = _answers({
        ("Bramble Electric", "Repairs & Maintenance"): {"cost_type": "O&M / Service", "confidence": 0.95},
        ("Glint Wash Solar", "Janitorial & Cleaning"): {"cost_type": "O&M / Service", "confidence": 0.9},
        ("Glint Wash Solar", "Partner Distributions"): {"cost_type": "not_om", "confidence": 0.99},
    })
    health = _Health()
    recs = wired.fetch_classified_costs("r", "t", "2021-01-01", "2026-12-01", _Conn(), True,
                                        CONFIG, health=health, ask=ask)
    assert ("Shield Insurance", "Insurance") not in asked     # a named QBO vendor is not re-asked
    got = sorted((r["vendor"], r["cost_type"], r["project"], r["amount"]) for r in recs)
    assert got == [("Bramble Electric", "O&M / Service", "Pine Hollow Solar LLC", 450.0),
                   ("Glint Wash Solar", "Panel Washing", "Pine Hollow Solar LLC", 300.0)]
    assert health.reasons == []


def test_review_pairs_are_left_out_and_listed(wired, capsys):
    ask, _ = _answers({
        ("Bramble Electric", "Repairs & Maintenance"): {"cost_type": "O&M / Service", "confidence": 0.5},
        ("Glint Wash Solar", "Janitorial & Cleaning"): {"cost_type": "Panel Washing", "confidence": 0.99},
        ("Glint Wash Solar", "Partner Distributions"): {"cost_type": "not_om", "confidence": 0.99},
    })
    recs = wired.fetch_classified_costs("r", "t", "2021-01-01", "2026-12-01", _Conn(), True,
                                        CONFIG, health=_Health(), ask=ask)
    assert {r["vendor"] for r in recs} == {"Glint Wash Solar"}
    out = capsys.readouterr().out
    assert "REVIEW: 1 payee pair(s)" in out and "Bramble Electric" in out


def test_an_outage_degrades_and_counts_nothing(wired):
    health = _Health()
    recs = wired.fetch_classified_costs("r", "t", "2021-01-01", "2026-12-01", _Conn(), False,
                                        CONFIG, health=health, ask=lambda batch: None)
    assert recs == []
    assert len(health.reasons) == 1 and "could not be classified" in health.reasons[0]


def test_a_dry_run_stores_no_verdict(wired, monkeypatch):
    saved = []
    monkeypatch.setattr(pay, "save_verdicts", lambda *a, **k: saved.append(a))
    ask, _ = _answers({k: {"cost_type": "not_om", "confidence": 0.99} for k in [
        ("Bramble Electric", "Repairs & Maintenance"), ("Glint Wash Solar", "Janitorial & Cleaning"),
        ("Glint Wash Solar", "Partner Distributions")]})
    wired.fetch_classified_costs("r", "t", "2021-01-01", "2026-12-01", _Conn(), True,
                                 CONFIG, ask=ask)
    assert saved == []


# ── a contract that ended ──────────────────────────────────────────────────

def test_an_ended_vendor_no_longer_makes_its_type_expected(fq):
    cfg = {"paths": {"vendor_type_map": {"heliodyne": "Preventative Maintenance"}}}
    old = [{"cost_type": "Preventative Maintenance", "txn_date": "2026-05-15"}]
    today = date(2026, 12, 2)
    assert fq.stale_cost_types(old, ["Preventative Maintenance"], cfg, today)
    cfg["paths"]["qbo_ended_vendors"] = ["heliodyne"]
    assert fq.stale_cost_types(old, ["Preventative Maintenance"], cfg, today) == []


# ── one source per vendor ──────────────────────────────────────────────────

class _LedgerConn:
    def __init__(self, rows):
        self.rows = rows
        self.updates = []

    def execute(self, sql, params=()):
        if sql.startswith("UPDATE"):
            self.updates.append(params)
            return _Rows([])
        return _Rows(self.rows)


def test_pdf_rows_of_a_qbo_vendor_are_superseded_not_deleted():
    conn = _LedgerConn([
        {"invoice_id": 5, "vendor_name": "DG Glint Wash Solar", "amount_usd": 350.0, "notes": ""},
        {"invoice_id": 6, "vendor_name": "Bramble Mow", "amount_usd": 200.0, "notes": "x"},
    ])
    done = pay.supersede_pdf_rows(conn, ["Glint Wash Solar"], "2026-12-02")
    assert [d["invoice_id"] for d in done] == [5]
    (note, invoice_id), = conn.updates
    assert invoice_id == 5 and "was $350.00" in note and "SUPERSEDED 2026-12-02" in note


def test_the_writers_never_delete():
    import inspect
    src = inspect.getsource(pay)
    assert "DELETE" not in src


def test_an_unclassed_payment_books_to_its_vendors_llc(wired, monkeypatch):
    """paths.qbo_vendor_llc: a single-site contractor's unclassed payment goes to
    its LLC instead of being spread by kW; a Class on the line still wins."""
    payments = [_purchase("7", "Glint Wash Solar", [_line(2400.0, "Janitorial & Cleaning")]),
                _purchase("8", "Glint Wash Solar", [_line(500.0, "Janitorial & Cleaning", "Fairhaven")])]
    monkeypatch.setattr(wired, "_fetch_payments", lambda *a, **k: payments)
    monkeypatch.setattr(wired, "_canonical_project_map", lambda: [
        ("pine hollow", "Pine Hollow Solar LLC"), ("fairhaven", "Fairhaven Solar LLC")])
    monkeypatch.setattr(wired, "_kw_shares", lambda conn: {"Pine Hollow Solar LLC": 0.5,
                                                           "Fairhaven Solar LLC": 0.5})
    ask, _ = _answers({("Glint Wash Solar", "Janitorial & Cleaning"):
                       {"cost_type": "Panel Washing", "confidence": 0.99}})
    cfg = {"paths": {**CONFIG["paths"], "qbo_vendor_llc": {"Glint Wash, LLC": "Pine Hollow Solar LLC"}}}
    recs = wired.fetch_classified_costs("r", "t", "2021-01-01", "2026-12-01", _Conn(), True,
                                        cfg, health=_Health(), ask=ask)
    got = sorted((r["qbo_txn_id"], r["project"], r["amount"]) for r in recs)
    assert got == [("7", "Pine Hollow Solar LLC", 2400.0), ("8", "Fairhaven Solar LLC", 500.0)]


def test_a_vendor_llc_mapping_to_an_unknown_llc_is_ignored(wired, monkeypatch):
    payments = [_purchase("7", "Glint Wash Solar", [_line(1000.0, "Janitorial & Cleaning")])]
    monkeypatch.setattr(wired, "_fetch_payments", lambda *a, **k: payments)
    monkeypatch.setattr(wired, "_kw_shares", lambda conn: {"Pine Hollow Solar LLC": 1.0})
    cfg = {"paths": {**CONFIG["paths"], "qbo_vendor_llc": {"Glint Wash": "Nowhere LLC"}}}
    recs = wired.fetch_classified_costs("r", "t", "2021-01-01", "2026-12-01", _Conn(), True,
                                        cfg, health=_Health(), ask=_answers({
                                            ("Glint Wash Solar", "Janitorial & Cleaning"):
                                            {"cost_type": "Panel Washing", "confidence": 0.99}})[0])
    assert [(r["project"], r["amount"]) for r in recs] == [("Pine Hollow Solar LLC", 1000.0)]


def test_a_configured_alias_ties_a_short_pdf_name_to_its_qbo_payee():
    """"HBE" is too short for same_vendor; paths.qbo_pdf_vendor_aliases names it."""
    config = {"paths": {"qbo_pdf_vendor_aliases": {"_note": "x", "HBE": "Heliodyne Bright Electric Inc."}}}
    aliases = pay.pdf_vendor_aliases(config)
    assert aliases == {"HBE": "Heliodyne Bright Electric Inc."}
    assert not pay.same_vendor("HBE", "Heliodyne Bright Electric Inc.")
    assert pay.same_pdf_vendor("HBE", "Heliodyne Bright Electric Inc.", aliases)
    assert pay.same_pdf_vendor("hbe", "Heliodyne Bright Electric", aliases)
    assert not pay.same_pdf_vendor("HBE", "Bramble Mow", aliases)
    assert not pay.same_pdf_vendor("HBE", "Heliodyne Bright Electric Inc.", {})


def test_supersede_follows_the_alias():
    conn = _LedgerConn([
        {"invoice_id": 7, "vendor_name": "HBE", "amount_usd": 280.0, "notes": ""},
        {"invoice_id": 8, "vendor_name": "HB", "amount_usd": 90.0, "notes": ""},
    ])
    done = pay.supersede_pdf_rows(conn, ["Heliodyne Bright Electric Inc."], "2026-12-03",
                                  {"HBE": "Heliodyne Bright Electric Inc."})
    assert [d["invoice_id"] for d in done] == [7]
    no_alias = _LedgerConn([{"invoice_id": 7, "vendor_name": "HBE", "amount_usd": 280.0, "notes": ""}])
    assert pay.supersede_pdf_rows(no_alias, ["Heliodyne Bright Electric Inc."], "2026-12-03") == []
