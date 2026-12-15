"""B4: a replay must not see the ticket's future.

The case file used to rewind only evidence and dispatch; the ticket row (status,
closed_at, every event time, notes), the mail thread, AP invoices, PM orders
and precedent were read as of today, so every replayed case looked CLOSED.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.om_case.case_file import build_case_file, render  # noqa: E402
from tests.unit.test_case_file import FakeAp, FakeMail, FakeOm, _conns  # noqa: E402


class RecordingAp(FakeAp):
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=()):
        self.sql.append((" ".join(sql.split()), list(params)))
        return super().execute(sql, params)


def _closed_ticket_om():
    om = FakeOm()
    om.ticket.update({
        "status": "CLOSED", "closed_at": "2026-10-20T00:00:00",
        "dispatch_email_sent_at": "2026-10-03T09:00:00",
        "vendor_confirmed": 1, "vendor_confirmed_at": "2026-10-15T00:00:00",
        "last_vendor_reply_at": "2026-10-16T00:00:00",
        "quote_detected_at": "2026-10-09T00:00:00", "quote_amount_usd": 450.0,
        "notes": "Invoice paid 2026-10-18 — all done",
    })
    return om


def test_a_closed_ticket_replayed_early_is_not_closed_and_has_no_future_events():
    case = build_case_file(42, conns=_conns(om=_closed_ticket_om()), mail=None,
                           as_of="2026-10-08T00:00:00")
    t = case.ticket
    assert t["status"] == "DISPATCHED", t["status"]
    assert t["closed_at"] is None
    assert t["vendor_confirmed_at"] is None and not t["vendor_confirmed"]
    assert t["last_vendor_reply_at"] is None
    assert t["quote_amount_usd"] is None
    assert t["dispatch_email_sent_at"] == "2026-10-03T09:00:00"
    assert t["notes"] is None, "notes hold later events and cannot be time-travelled"
    assert not case.is_closed
    text = render(case)
    assert "CLOSED" not in text.split("[TICKET]")[1].split("[ASSET]")[0]
    assert "REBUILT" in text and "not time-travelled" in text


def test_before_dispatch_the_rebuilt_status_is_monitoring():
    case = build_case_file(42, conns=_conns(om=_closed_ticket_om()), mail=None,
                           as_of="2026-10-02T00:00:00")
    assert case.ticket["status"] == "MONITORING"
    assert case.ticket["dispatch_email_sent_at"] is None


def test_a_ticket_that_has_not_moved_keeps_its_status():
    om = FakeOm()                      # DISPATCHED, nothing after as_of
    om.ticket["dispatch_email_sent_at"] = "2026-10-03T09:00:00"
    case = build_case_file(42, conns=_conns(om=om), mail=None,
                           as_of="2026-10-08T00:00:00")
    assert case.ticket["status"] == "DISPATCHED"
    assert not any("REBUILT" in f for f in case.facts)


def test_thread_messages_after_as_of_are_not_shown():
    # FakeMail dates every message 2026-10-06.
    before = build_case_file(42, conns=_conns(), mail=FakeMail(),
                             as_of="2026-10-05T00:00:00")
    after = build_case_file(42, conns=_conns(), mail=FakeMail(),
                            as_of="2026-10-07T00:00:00")
    assert before.thread == []
    assert len(after.thread) == 3


def test_ap_invoices_and_precedent_are_bounded_by_as_of():
    ap = RecordingAp()
    case = build_case_file(42, conns=_conns(ap=ap), mail=None,
                           as_of="2026-10-08T00:00:00")
    sql, params = ap.sql[0]
    assert "email_received_at <= ?" in sql
    assert "2026-10-08T00:00:00" in params
    assert case.precedent == []
    assert any("precedent is not consulted" in f for f in case.facts)


def test_without_as_of_nothing_is_rewound():
    case = build_case_file(42, conns=_conns(om=_closed_ticket_om()), mail=None)
    assert case.ticket["status"] == "CLOSED"
    assert case.ticket["closed_at"] == "2026-10-20T00:00:00"
