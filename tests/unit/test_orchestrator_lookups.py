"""The orchestrator's read paths and recipes, against fakes shaped like production.

The invoice fixture reproduces the 2026-12-02 case with synthetic names: the
asker typed a transposed number, AP holds the real one filed (not paid), the
O&M cost scan dated it from a line item, the vendor sent a reminder, and our
own reply said it was paid — quoted history below the reply must not count.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core.orchestrator import entities, lookups, recipes
from tests.support.fake_db import FakeConn

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
VENDOR = "Heliodyne Electric Company"


@pytest.fixture(autouse=True)
def _tenant(monkeypatch):
    monkeypatch.setattr(entities, "internal_domains", lambda: {"ours.example"})
    monkeypatch.setattr(lookups, "internal_domains", lambda: {"ours.example"})
    monkeypatch.setattr("core.email_subject.internal_subject_prefix", lambda: "SIPP - ")


def _ap(rows):
    return FakeConn().route("SELECT DISTINCT vendor_name, email_sender FROM invoices", [
        {"vendor_name": r["vendor_name"], "email_sender": r.get("email_sender")} for r in rows
    ]).route("FROM invoices ORDER BY id", rows)


def _om(costs, vendors=()):
    return (FakeConn()
            .route("FROM vendor_contacts", list(vendors))
            .route("SELECT DISTINCT vendor_name FROM invoice_history",
                   [{"vendor_name": c["vendor_name"]} for c in costs])
            .route("FROM invoice_history ORDER BY invoice_id", costs))


AP_ROW = {"id": 901, "vendor_name": "HELIODYNE-ELECTRIC CO", "invoice_number": "48213A",
          "amount_due": 798.0, "invoice_date": "2026-09-15", "due_date": "2026-10-15",
          "status": "filed", "email_received_at": "2026-10-05T16:00:00Z",
          "email_sender": "Billing <billing@helio.example>",
          "email_subject": "REMINDER: Invoice # 48213A", "gmail_thread_id": "t1",
          "attachment_filename": "48213A.pdf", "filed_path": "x", "filed_at": "2026-11-18",
          "paid_at": None, "billed_to_llc": "Pine Hollow Solar LLC",
          "classification": "invoice", "description": ""}
COST_ROW = {"invoice_id": 9, "project_co": "Pine Hollow Solar LLC", "vendor_name": "Heliodyne Electric",
            "invoice_num": "48213A", "invoice_date": "2026-06-26", "amount_usd": 798.0,
            "cost_type": "O&M / Service", "source": "pdf_scan", "status": None,
            "pdf_path": "p", "qbo_txn_id": None}


class FakeMail:
    def __init__(self, messages, bodies):
        self.messages, self.bodies, self.queries = messages, bodies, []

    def fetch_messages(self, query, max_results, newer_than_days, folder_scope):
        self.queries.append((query, newer_than_days, folder_scope))
        num = query.strip('"')
        return SimpleNamespace(messages=[m for m in self.messages if num in m.subject])

    def get_message(self, message_id, include_body):
        return SimpleNamespace(body=self.bodies[message_id], date="2026-10-13")


def _msg(mid, sender, subject, date):
    return SimpleNamespace(message_id=mid, thread_id="t1", date=date, from_=sender, to=[],
                           subject=subject)


MAIL = FakeMail(
    [_msg("m1", "Billing <billing@helio.example>", "REMINDER: Invoice # 48213A", "2026-10-05"),
     _msg("m2", "Me <me@ours.example>", "Re: REMINDER: Invoice # 48213A", "2026-10-13"),
     _msg("m3", "Me <me@ours.example>", "Re: REMINDER: Invoice # 48213A", "2026-10-13"),
     _msg("m4", "SIPP <sipp@ours.example>", "SIPP - Weekly AP summary 48213A", "2026-10-20")],
    {"m2": "Hello, this invoice was paid electronically. Payment $798.00 sent Oct 13.\n\n"
           "On Mon, Oct 5, 2026 Billing wrote:\n> please pay",
     "m3": "Thanks for the update.\n\nOn Mon, Oct 5, 2026 Billing wrote:\n"
           "> If payment has already been processed, please disregard."})


def _lifecycle(number="48123A", mail=MAIL, **kw):
    return lookups.invoice_lifecycle(vendor="heliodyne electric", invoice_number=number,
                                     ap_conn=_ap([AP_ROW]), om_conn=_om([COST_ROW]),
                                     mail_provider=mail, now=NOW, **kw)


def test_transposed_number_reports_the_near_miss_not_no():
    res = _lifecycle()
    assert res["ap"]["exact"] == []
    assert [(r["id"], r["near_miss"]) for r in res["ap"]["near_misses"]] == [(901, "transposed digits")]
    assert res["costs"]["near_misses"][0]["invoice_num"] == "48213A"
    assert res["vendor"]["canonical"] in {VENDOR, "HELIODYNE-ELECTRIC CO", "Heliodyne Electric"}


def test_mail_searches_both_numbers_and_drops_platform_mail():
    res = _lifecycle()
    assert set(res["mail"]["searched_numbers"]) == {"48123A", "48213A"}
    subjects = [m["subject"] for m in res["mail"]["messages"]]
    assert not any(s.startswith("SIPP - ") for s in subjects)
    directions = {m["message_id"]: m["direction"] for m in res["mail"]["messages"]}
    assert directions == {"m1": "vendor", "m2": "ours", "m3": "ours"}


def test_only_our_own_words_count_as_a_payment_claim():
    res = _lifecycle()
    claims = res["mail"]["payment_claims"]
    assert [c["message_id"] for c in claims] == ["m2"]          # m3's match is quoted history
    assert claims[0]["amounts"] == [798.0]
    assert res["paid"]["status"] == "claimed"


def test_exact_match_with_ap_paid_status_is_yes():
    row = {**AP_ROW, "status": "paid", "paid_at": "2026-10-14"}
    res = lookups.invoice_lifecycle(vendor="Heliodyne", invoice_number="48213A",
                                    ap_conn=_ap([row]), om_conn=_om([COST_ROW]),
                                    mail_provider=None, now=NOW)
    assert res["ap"]["exact"][0]["id"] == 901
    assert res["paid"]["status"] == "yes"
    assert res["mail"]["checked"] is False and "no mail provider" in res["mail"]["reason"]


def test_qbo_row_with_the_same_amount_is_payment_evidence():
    qbo = {**COST_ROW, "invoice_id": 10, "source": "qbo", "invoice_num": None,
           "invoice_date": "2026-10-13", "qbo_txn_id": "77"}
    res = lookups.invoice_lifecycle(vendor="Heliodyne", invoice_number="48213A",
                                    ap_conn=_ap([AP_ROW]), om_conn=_om([COST_ROW, qbo]),
                                    mail_provider=None, now=NOW)
    assert res["paid"]["status"] == "yes"
    assert res["paid"]["evidence"][0]["kind"] == "qbo"


def test_scoped_session_never_searches_the_mailbox_and_hides_other_llcs():
    mail = FakeMail([], {})
    res = _lifecycle(mail=mail, scope_names={"Fairhaven Solar LLC"})
    assert mail.queries == []
    assert res["mail"]["checked"] is False and "scoped" in res["mail"]["reason"]
    assert res["ap"]["near_misses"] == [] and res["costs"]["near_misses"] == []


def test_a_failed_mail_search_is_reported_not_read_as_nothing():
    class Broken:
        def fetch_messages(self, **kw):
            raise RuntimeError("auth expired")
    res = _lifecycle(mail=Broken())
    assert res["mail"]["checked"] is False
    assert "auth expired" in res["mail"]["reason"]
    assert any(s["source"] == "mailbox" and not s["checked"] for s in res["sources"])


def test_render_invoice_flags_the_date_difference_and_the_unpaid_ap_row():
    text = recipes.render_invoice(_lifecycle())
    assert "Did you mean 48213A?" in text
    assert "date differs" in text
    assert "still shows AP #901" in text
    assert "mailbox ✓" in text


# ── site performance ───────────────────────────────────────────────────────

def _cf(inv_id, name, statuses, start=25):
    return [{"inverter_id": inv_id, "ae_site_name": "Pine Hollow", "ae_inverter_name": name,
             "report_date": f"2026-11-{start + i:02d}", "cf_pct": 1.4 if s != "normal" else 2.1,
             "status": s, "site_avg_cf_pct": 2.0} for i, s in enumerate(statuses)]


def _site_conn(tickets):
    rows = (_cf(1, "Inv 1", ["normal"] * 7)
            + _cf(2, "Inv 2", ["normal", "normal", "underperforming", "underperforming",
                               "underperforming", "underperforming", "underperforming"])
            + _cf(3, "Inv 3", ["normal"] * 6 + ["non-working"])
            + _cf(4, "Inv 4", ["underperforming"] * 6 + ["normal"])
            + _cf(5, "Inv 5", ["underperforming"] * 5))       # stale: no reading on the latest day
    return (FakeConn().route("FROM inverter_registry ir LEFT JOIN", rows)
            .route("FROM incident_tracker WHERE status <> 'CLOSED'", tickets))


def _ticket(iid, inv, status, sent="2026-10-20T00:00:00", reply=None):
    return {"incident_id": iid, "site_id": 3, "inverter_id": inv, "ae_site_name": "Pine Hollow",
            "ae_inverter_name": f"Inv {inv}", "status": status, "priority": "BATCH",
            "origin": "alsoenergy", "fault_type": "Underperforming",
            "detected_at": "2026-10-01T00:00:00", "vendor_id": 7,
            "dispatch_email_sent_at": sent, "last_vendor_reply_at": reply,
            "vendor_confirmed": 0, "has_thread": True}


@pytest.fixture
def _site(monkeypatch):
    monkeypatch.setattr(lookups, "resolve_site", lambda conn, text: {
        "site_id": 3, "project_co": "Pine Hollow Solar LLC", "ae_site_names": ["Pine Hollow"]})
    monkeypatch.setattr(lookups, "_om_threshold", lambda name, default: 3)


def test_flagging_uses_the_streak_and_the_latest_reading(_site):
    perf = lookups.site_performance(site="pine hollow", om_conn=_site_conn([]), now=NOW)
    flagged = {i["inverter_id"]: i for i in perf["flagged"]}
    assert set(flagged) == {2, 3}          # 1 normal, 4 recovered, 5 stale
    assert flagged[2]["flagged_streak_days"] == 5
    assert flagged[3]["latest"]["status"] == "non-working"
    stale = next(i for i in perf["inverters"] if i["inverter_id"] == 5)
    assert stale["no_recent_data"] and not stale["flagged"]


def test_scope_refuses_another_portfolios_site(_site):
    perf = lookups.site_performance(site="pine hollow", om_conn=_site_conn([]),
                                    scope_llcs={"Fairhaven Solar LLC"}, now=NOW)
    assert perf["resolved"] is None and "scope" in perf["error"]


def test_workflow_creates_dispatches_and_chases(_site):
    tickets = [_ticket(325, 2, "DISPATCHED"),                # silent since 10-20 -> 43 days
               _ticket(330, 3, "MONITORING", sent=None)]
    perf = lookups.site_performance(site="pine hollow", om_conn=_site_conn(tickets), now=NOW)
    props = recipes.plan_ticket_workflow(perf, stall_days=14)
    got = {(p.action, str(p.args.get("incident_id") or p.args.get("incident_ids")
                          or p.args.get("inverter_id"))) for p in props}
    assert got == {("run_case_agent", "325"), ("dispatch_incidents", "[330]")}


def test_workflow_opens_a_ticket_only_where_none_exists(_site):
    perf = lookups.site_performance(site="pine hollow", om_conn=_site_conn([]), now=NOW)
    props = recipes.plan_ticket_workflow(perf, stall_days=14)
    assert sorted(p.args["inverter_id"] for p in props if p.action == "create_ticket") == [2, 3]
    assert all(p.args["then_dispatch"] for p in props)


def test_a_recent_vendor_reply_is_not_a_stall(_site):
    tickets = [_ticket(325, 2, "DISPATCHED", reply="2026-11-28T00:00:00")]
    perf = lookups.site_performance(site="pine hollow", om_conn=_site_conn(tickets), now=NOW)
    props = recipes.plan_ticket_workflow(perf, stall_days=14)
    assert [p.action for p in props] == ["create_ticket"]      # only inverter 3


def test_site_recipe_proposes_only_when_asked_and_observes_what_it_showed(_site):
    tickets = [_ticket(325, 2, "DISPATCHED")]
    quiet = recipes.site_performance({"site": "pine hollow"}, om_conn=_site_conn(tickets),
                                     scope_llcs=None, stall_days=14)
    assert quiet.proposals == []
    acted = recipes.site_performance({"site": "pine hollow", "wants_action": True},
                                     om_conn=_site_conn(tickets), scope_llcs=None, stall_days=14)
    assert acted.proposals and "nothing happens until you approve" in acted.answer
    assert acted.observed_inverters == {2, 3} and acted.observed_incidents == {325}


def test_vendor_without_a_number_lists_recent_invoices_newest_first():
    older = {**AP_ROW, "id": 500, "invoice_number": "48090", "email_received_at": "2026-06-01"}
    other = {**AP_ROW, "id": 501, "vendor_name": "Maplewood Mowing", "invoice_number": "9"}
    res = lookups.vendor_invoices(vendor="heliodyne electric", ap_conn=_ap([older, AP_ROW, other]),
                                  om_conn=_om([COST_ROW]))
    assert [r["id"] for r in res["invoices"]] == [901, 500]
    text = recipes.render_vendor_invoices(res)
    assert "| 901 | 48213A |" in text and "Maplewood" not in text


def test_invoice_recipe_with_a_vendor_and_no_number_does_not_dead_end():
    r = recipes.invoice_status({"vendor": "heliodyne"}, ap_conn=_ap([AP_ROW]),
                               om_conn=_om([COST_ROW]), mail_provider=None,
                               scope_names=None, mail_days=180)
    assert "48213A" in r.answer and "Which invoice" not in r.answer


def test_a_stale_qbo_feed_is_unknown_not_unpaid():
    """Production's QBO rows stopped at 2025-05 while a 2026 invoice was asked
    about: "no QBO payment" there means "not ingested", never "not paid"."""
    old_qbo = {**COST_ROW, "invoice_id": 3, "source": "qbo", "invoice_num": None,
               "invoice_date": "2025-05-01", "amount_usd": 50.0, "vendor_name": "Maplewood Mowing"}
    res = lookups.invoice_lifecycle(vendor="Heliodyne", invoice_number="48213A",
                                    ap_conn=_ap([AP_ROW]), om_conn=_om([COST_ROW, old_qbo]),
                                    mail_provider=None, now=NOW)
    assert res["paid"]["qbo_feed_stale"] and res["paid"]["qbo_feed_through"] == "2025-05-01"
    text = recipes.render_invoice(res)
    assert "Payment status unknown" in text and "2025-05-01" in text
    assert "No payment evidence found" not in text


def test_a_current_qbo_feed_without_a_match_still_says_none_found():
    newer = {**COST_ROW, "invoice_id": 3, "source": "qbo", "invoice_num": None,
             "invoice_date": "2026-11-20", "amount_usd": 50.0, "vendor_name": "Maplewood Mowing"}
    res = lookups.invoice_lifecycle(vendor="Heliodyne", invoice_number="48213A",
                                    ap_conn=_ap([AP_ROW]), om_conn=_om([COST_ROW, newer]),
                                    mail_provider=None, now=NOW)
    assert not res["paid"]["qbo_feed_stale"]
    assert "No payment evidence found" in recipes.render_invoice(res)


def _qbo(iid, txn, amount, when, llc="Pine Hollow Solar LLC"):
    return {**COST_ROW, "invoice_id": iid, "source": "qbo", "invoice_num": None,
            "invoice_date": when, "amount_usd": amount, "qbo_txn_id": txn, "status": "active",
            "project_co": llc, "vendor_name": "Heliodyne Electric Company"}


def test_a_typo_still_finds_the_qbo_payment_of_the_near_miss():
    res = lookups.invoice_lifecycle(
        vendor="Heliodyne", invoice_number="48123A", ap_conn=_ap([AP_ROW]),
        om_conn=_om([COST_ROW, _qbo(70, "3697", 798.0, "2026-10-13")]), mail_provider=None, now=NOW)
    assert res["paid"]["status"] == "yes"
    assert res["paid"]["evidence"][0]["qbo_txn_id"] == "3697"
    text = recipes.render_invoice(res)
    assert "QBO payment $798.00 on 2026-10-13 (txn 3697)" in text
    assert "still shows AP #901" in text


def test_a_split_payment_is_matched_on_its_total_and_never_before_the_invoice():
    split = [_qbo(71, "9", 500.0, "2026-10-01"), _qbo(72, "9", 298.0, "2026-10-01", "Fairhaven Solar LLC")]
    early = [_qbo(73, "8", 798.0, "2026-06-01")]          # same amount, before the invoice
    res = lookups.invoice_lifecycle(vendor="Heliodyne", invoice_number="48213A",
                                    ap_conn=_ap([AP_ROW]), om_conn=_om([COST_ROW, *early, *split]),
                                    mail_provider=None, now=NOW)
    ev = res["paid"]["evidence"]
    assert [e["qbo_txn_id"] for e in ev] == ["9"]
    assert ev[0]["llcs"] == ["Fairhaven Solar LLC", "Pine Hollow Solar LLC"]


def test_a_vendor_billing_the_same_amount_again_is_only_probably_paid():
    twin = {**AP_ROW, "id": 488, "invoice_number": "65100", "invoice_date": "2026-06-01"}
    res = lookups.invoice_lifecycle(
        vendor="Heliodyne", invoice_number="48213A", ap_conn=_ap([twin, AP_ROW]),
        om_conn=_om([COST_ROW, _qbo(70, "3697", 798.0, "2026-10-13")]), mail_provider=None, now=NOW)
    assert res["paid"]["status"] == "likely"
    text = recipes.render_invoice(res)
    assert "Probably paid" in text and "AP #488" in text
