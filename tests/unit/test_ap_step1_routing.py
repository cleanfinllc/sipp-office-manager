"""AP step 1 — what does NOT become a review row (2026-12-11).

The review queue held 213 rows, nearly all noise. Two routes now keep noise out
while leaving every document reachable:

* AR documents (an invoice WE issued, a customer's payment TO us) get no row
  and no Drive copy. The message gets the AR Gmail labels instead, applied with
  the Completed label AFTER the commit, and a message that was only AR records
  `ar_routed` so the mailbox-wide requeue does not hand it back every run.
  Without a configured AR label tree, an AR document stays a review row.
* When a message carries a bill, its readable report / other PDFs (a site
  survey beside a vendor's invoice) are supporting documents: noted in the scan
  log, left in the email. A scanned PDF with no text is NOT supporting — it may
  be a second bill.

Drives the real `fetch_invoices` with the fakes from
test_ap_step1_commit_order.py.
"""
from __future__ import annotations

from dataclasses import dataclass

import importlib.util
import sys
from pathlib import Path

import pytest

from tests.unit.test_ap_step1_commit_order import (
    CONFIG, Att, FakeConn, FakeProvider, FakeStore,
)

AP = Path(__file__).resolve().parents[2] / "modules" / "ap-checker" / "scripts"


@pytest.fixture(scope="module")
def step1():
    spec = importlib.util.spec_from_file_location("ap_step1_routing", AP / "step1_fetch.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ap_step1_routing"] = mod
    spec.loader.exec_module(mod)
    return mod

AR_ROUTE = {"ar_invoice": ["Acme-ar", "Acme-ar/Invoices"],
            "ar_remittance": ["Acme-ar", "Acme-ar/Paid"]}

# filename -> (status, classification, reason) the stubbed classifier returns
VERDICTS = {
    "bill.pdf": ("invoice", "invoice", "regex+LLM confirmed"),
    "survey.pdf": ("review", "report", "report signals detected: site survey"),
    "w9.pdf": ("review", "other", "no invoice or report signals found"),
    "scan.pdf": ("review", "other", "no text extracted — likely a scanned image"),
    "ppa.pdf": ("review", "ar_invoice", "Gemini → 'ar_invoice': biller is our LLC"),
    "remit.pdf": ("review", "ar_remittance", "payment notice signal; payee is ours"),
    "receipt.pdf": ("review", "payment_notice", "we paid a vendor"),
}


@dataclass
class LabelProvider(FakeProvider):
    def __post_init__(self):
        self.adds: dict[str, list] = {}
        self.created: list[str] = []

    def list_labels(self):
        return [{"id": "L1", "name": "Acme-invoice/Completed"}]

    def create_label(self, name):
        self.created.append(name)
        return {"id": "ID:" + name}

    def modify_message_labels(self, mid, add_label_ids=None, remove_label_ids=None):
        super().modify_message_labels(mid, add_label_ids, remove_label_ids)
        self.adds[mid] = list(add_label_ids or [])


def _run(step1, monkeypatch, provider, conn, *, ar_route=AR_ROUTE, inbox=True, **kw):
    monkeypatch.setattr(step1, "init_db", lambda c=None: True)
    monkeypatch.setattr(step1, "open_db", lambda c=None: (conn, None, None))
    monkeypatch.setattr(step1, "save_db", lambda c, d=None, t=None: (c.commit(), c.close()))
    monkeypatch.setattr(step1, "get_gmail_provider", lambda c: provider)
    monkeypatch.setattr(step1, "classify_pdf",
                        lambda b, f, sender="", subject="", vendor_context=None: VERDICTS[f])
    monkeypatch.setattr(step1, "identify_vendor_for_intake", lambda *a, **k: ("Acme Solar", 0.9))
    monkeypatch.setattr(step1, "_extract_pdf_text", lambda b: "text")
    monkeypatch.setattr(step1, "_ar_route", lambda: dict(ar_route))
    import core.gmail_intake as gi
    monkeypatch.setattr(gi, "ar_keeps_inbox", lambda: inbox)
    store = FakeStore()
    step1.fetch_invoices(CONFIG, store=store, **kw)
    return store


def _rows(conn):
    """(message_id, filename, status, classification) of committed invoice rows."""
    out = []
    for _k, mid, fname, params in conn.committed_invoices:
        status = params[10] if len(params) == 16 else params[8]
        cls = params[11] if len(params) == 16 else params[9]
        out.append((mid, fname, status, cls))
    return out


def _scan(conn, mid):
    return [(r, n) for _k, m, r, n in conn.committed_scan if m == mid]


def _atts(*names):
    return [Att(n, n.encode()) for n in names]


def test_supporting_pdfs_ride_with_the_bill_but_a_scan_does_not(step1, monkeypatch):
    events: list = []
    conn = FakeConn(events)
    prov = LabelProvider(events, mails={"m1": _atts("bill.pdf", "survey.pdf", "w9.pdf", "scan.pdf")})
    store = _run(step1, monkeypatch, prov, conn)

    rows = _rows(conn)
    assert ("m1", "bill.pdf", "fetched", "invoice") in rows
    assert ("m1", "scan.pdf", "review", "other") in rows, "a scanned PDF may be a second bill"
    assert {r[1] for r in rows} == {"bill.pdf", "scan.pdf"}
    assert not any("survey" in p or "w9" in p for p in store.files)
    (result, notes), = _scan(conn, "m1")
    assert result == "ok"
    assert "supporting attachment(s) left in the email: survey.pdf [report], w9.pdf [other]" in notes


def test_a_report_with_no_bill_is_still_a_review_row(step1, monkeypatch):
    events: list = []
    conn = FakeConn(events)
    prov = LabelProvider(events, mails={"m1": _atts("survey.pdf")})
    _run(step1, monkeypatch, prov, conn)
    assert _rows(conn) == [("m1", "survey.pdf", "review", "report")]


def test_an_ar_only_message_gets_ar_labels_after_the_commit_and_no_row(step1, monkeypatch):
    events: list = []
    conn = FakeConn(events)
    prov = LabelProvider(events, mails={"m1": _atts("ppa.pdf", "remit.pdf")})
    store = _run(step1, monkeypatch, prov, conn)

    assert _rows(conn) == []
    assert not store.files, "AR documents are not copied into the AP inbox"
    (result, notes), = _scan(conn, "m1")
    assert result == "ar_routed"
    assert "ppa.pdf [ar_invoice]" in notes and "remit.pdf [ar_remittance]" in notes
    adds = prov.adds["m1"]
    assert adds[0] == "L1", "the Completed label"
    assert set(adds[1:]) == {"ID:Acme-ar", "ID:Acme-ar/Invoices", "ID:Acme-ar/Paid", "INBOX"}
    # Commit, then acknowledge.
    assert events.index("COMMIT") < events.index(("LABEL", "m1"))
    assert "ar_routed" in step1.NO_ROW_RESULTS


def test_inbox_is_not_restored_when_ar_does_not_keep_the_inbox(step1, monkeypatch):
    events: list = []
    conn = FakeConn(events)
    prov = LabelProvider(events, mails={"m1": _atts("ppa.pdf")})
    _run(step1, monkeypatch, prov, conn, inbox=False)
    assert "INBOX" not in prov.adds["m1"]


def test_a_mixed_message_keeps_its_bill_and_routes_its_ar_document(step1, monkeypatch):
    events: list = []
    conn = FakeConn(events)
    prov = LabelProvider(events, mails={"m1": _atts("bill.pdf", "ppa.pdf", "receipt.pdf")})
    _run(step1, monkeypatch, prov, conn)
    rows = {r[1]: r for r in _rows(conn)}
    assert set(rows) == {"bill.pdf", "receipt.pdf"}
    assert rows["receipt.pdf"][2:] == ("review", "payment_notice"), (
        "a vendor receipt is neither AR nor a supporting report")
    (result, _notes), = _scan(conn, "m1")
    assert result == "ok"
    assert "ID:Acme-ar/Invoices" in prov.adds["m1"]


def test_without_an_ar_label_tree_ar_documents_stay_in_review(step1, monkeypatch):
    events: list = []
    conn = FakeConn(events)
    prov = LabelProvider(events, mails={"m1": _atts("ppa.pdf")})
    _run(step1, monkeypatch, prov, conn, ar_route={})
    assert _rows(conn) == [("m1", "ppa.pdf", "review", "ar_invoice")]
    assert prov.adds["m1"] == ["L1"]
    assert _scan(conn, "m1")[0][0] == "ok"


def test_dry_run_labels_nothing(step1, monkeypatch):
    events: list = []
    conn = FakeConn(events)
    prov = LabelProvider(events, mails={"m1": _atts("ppa.pdf")})
    _run(step1, monkeypatch, prov, conn, dry_run=True)
    assert prov.adds == {} and not conn.committed_scan


@pytest.mark.parametrize("names,expect", [
    ({"parent": "A", "invoices": "A/Invoices", "paid": "A/Paid"},
     {"ar_invoice": ["A", "A/Invoices"], "ar_remittance": ["A", "A/Paid"]}),
    ({"parent": "CHANGE_ME-ar", "invoices": "CHANGE_ME-ar/Invoices", "paid": "CHANGE_ME-ar/Paid"}, {}),
    ({"parent": "A", "invoices": "A/Invoices"}, {}),
])
def test_ar_route_comes_from_the_mail_routing_tree(step1, monkeypatch, names, expect):
    import core.gmail_intake as gi
    monkeypatch.setattr(gi, "ar_labels", lambda: names)
    assert step1._ar_route() == expect


def test_requeue_sweep_leaves_ar_routed_messages_alone(step1):
    class Conn:
        def execute(self, sql, params=None):
            flat = " ".join(sql.split())

            class C:
                def __init__(self, rows):
                    self.rows = rows

                def fetchall(self):
                    return self.rows
            if "FROM ap_scan_log" in flat:
                return C([{"gmail_message_id": "a", "result": "ar_routed"},
                          {"gmail_message_id": "b", "result": "ok"}])
            return C([])

    @dataclass
    class P:
        def fetch_messages(self, **kw):
            from tests.unit.test_ap_step1_commit_order import Msg, Page
            return Page([Msg("a"), Msg("b")])

    out = step1.completed_without_rows(Conn(), P(), "X/Completed")
    assert [m for m, _ in out] == ["b"]
