"""4-monitor-threads.py — WS5 items 2, 3 and 4 (AGENT_HARDENING_PLAN.md).

Fixtures are the shapes the monitor really reads: a reply whose quoted history
is OUR rendered dispatch email (which says "provide a written quote" and "cost
items over $500 require written approval"), a Google Group relay
(``'Acme Pest' via Operations <operations@<our-domain>>``), and the thread
dict the Graph/Gmail providers return.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
SCRIPTS = ROOT / "modules" / "om-manager" / "scripts"


def _load(name, filename):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules[name] = mod
    return mod


@pytest.fixture(scope="module")
def mon():
    return _load("om_monitor_edges_under_test", "4-monitor-threads.py")


@pytest.fixture(scope="module")
def dispatch():
    return _load("om_dispatch_for_monitor_edges", "3-dispatch.py")


@pytest.fixture(autouse=True)
def _no_llm(mon, monkeypatch):
    monkeypatch.setattr(mon, "_LLM_OK", False)
    monkeypatch.setattr(mon, "classify_vendor_reply", lambda text, cfg: "acknowledged")


def _rendered_dispatch_body(dispatch, monkeypatch):
    monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
    monkeypatch.setattr(dispatch, "_llm_opening", lambda *a, **k: "Hello.")
    inc = {"incident_id": 146, "ae_site_name": "City of Fairhaven - Civic Annex",
           "ae_inverter_name": "INVERTER 12", "fault_type": "2640 - Chint faults",
           "fault_details": "string fault", "detected_at": "2026-06-14",
           "priority": "HIGH_PRIORITY", "duration_at_detection": "3d"}
    _subject, body = dispatch.compose_dispatch_email(
        inc, {"company_name": "V", "dispatch_email": "v@x.com", "vendor_id": 1,
              "contact_name": "C"}, None, None, {}, site_kw_dc=100)
    return body


class Cur:
    def __init__(self, rows):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


VENDOR = {"vendor_id": 3, "company_name": "Acme Pest", "specialty": "Vegetation/Pest Control",
          "dispatch_email": "jdoe@acmepest.example", "contact_name": "John Doe"}


class FakeConn:
    def __init__(self):
        self.writes: list[tuple[str, tuple]] = []
        self.commits = 0

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        low = s.lower()
        if "from vendor_contacts" in low:
            return Cur([VENDOR])
        if low.startswith("select") and "from dispatch_log" in low:
            return Cur([])
        if low.startswith("insert into dispatch_log"):
            self.writes.append((s, tuple(params)))
            return Cur([{"log_id": len([w for w in self.writes
                                        if w[0].startswith("INSERT INTO dispatch_log")]),
                         "ticket_id": "t-1"}])
        self.writes.append((s, tuple(params)))
        return Cur([])

    def commit(self):
        self.commits += 1

    def tracker_updates(self):
        return [w for w in self.writes if w[0].startswith("UPDATE incident_tracker")]

    def drafts_logged(self):
        return [w for w in self.writes if w[0].startswith("INSERT INTO dispatch_log")]


class FakeGmail:
    def __init__(self, thread=None, fail_draft=False, thread_error=None):
        self.thread = thread
        self.fail_draft = fail_draft
        self.thread_error = thread_error
        self.drafts: list[dict] = []

    def get_thread(self, thread_id):
        if self.thread_error:
            raise self.thread_error
        return self.thread

    def create_draft(self, to, subject, body, **kw):
        if self.fail_draft:
            raise RuntimeError("gmail 503")
        self.drafts.append({"to": to, "subject": subject})
        n = len(self.drafts)
        return SimpleNamespace(draft_id=f"r-{n}", message_id=f"m{n}")


def _ticket(iid, **kw):
    base = {"incident_id": iid, "gmail_thread_id": "thr1", "gmail_message_id": "disp1",
            "vendor_id": 3, "last_vendor_reply_at": None, "quote_amount_usd": None,
            "approval_draft_created": 0, "vendor_confirmed": 0, "status": "DISPATCHED",
            "ae_site_name": "Fairhaven", "ae_inverter_name": f"INVERTER {iid}",
            "fault_type": "Chint", "detected_at": "2026-06-14T10:00:00",
            "dispatch_email_sent_at": "2026-06-14T11:00:00"}
    base.update(kw)
    return base


def _thread(reply_body, reply_from="John Doe <jdoe@acmepest.example>"):
    return {"messages": [
        {"id": "disp1", "body": "dispatch", "from": "ops@example-tenant.com",
         "date": "2026-06-14T11:00:00+00:00"},
        {"id": "reply1", "body": reply_body, "from": reply_from,
         "date": "2026-06-15T09:00:00+00:00"},
    ]}


CONFIG = {"mode": "test", "email": {"test_subject_prefix": "[TEST] "}}


# ── Item 2: quoted dispatch is not a quote; negations are not completions ────

class TestQuotedDispatchIsNotAQuote:
    def test_reply_quoting_our_rendered_dispatch_yields_no_quote_and_no_completion(
            self, mon, dispatch, monkeypatch):
        quoted = "\n".join("> " + ln for ln in
                           _rendered_dispatch_body(dispatch, monkeypatch).splitlines())
        reply = ("Received, ETA Thursday.\n\nOn Mon, Jun 15, 2026 at 8:00 AM Ops "
                 f"<ops@example-tenant.com> wrote:\n{quoted}")
        conn, gmail = FakeConn(), FakeGmail(_thread(reply))
        sig = mon.scan_thread(gmail, conn, _ticket(146), CONFIG)
        assert sig["replied"] is True
        assert sig["quote_detected"] is False
        assert sig["completion"] is False
        assert gmail.drafts == []
        assert not any("quote_amount_usd" in w[0] for w in conn.tracker_updates())

    def test_inline_echo_of_the_threshold_sentence_is_not_a_quote(self, mon):
        # No quote markers at all (a client that flattens the original inline).
        text = ("Received, ETA Thursday. IMPORTANT: All cost items over $500 require "
                "written approval from Acme Solar before work proceeds. Please do not "
                "order parts or begin work without prior approval.")
        assert mon.detect_quote(mon.clean_reply_text(text)) == (False, None)
        assert mon.detect_quote(text) == (False, None)

    def test_a_real_quote_is_still_detected(self, mon):
        text = "Parts quote: replacement IGBT board and labor, total cost $1,240.00."
        assert mon.detect_quote(mon.clean_reply_text(text)) == (True, 1240.0)

    @pytest.mark.parametrize("text,expected", [
        ("Not yet completed, parts are on order.", False),
        ("The repair is not complete; tech returns Friday.", False),
        ("Incomplete - waiting on a part.", False),
        ("Will be completed on Friday.", False),
        ("The previous contractor abandoned the job.", False),
        ("Work completed, inverter back online.", True),
        ("Replaced the board, tested and operational.", True),
        ("All done. Closed out.", True),
    ])
    def test_completion_keywords_respect_negation_and_word_boundaries(
            self, mon, text, expected):
        assert mon._detect_completion_keywords(text) is expected

    def test_llm_string_false_is_false(self, mon, monkeypatch):
        monkeypatch.setattr(mon, "_LLM_OK", True)
        monkeypatch.setattr(mon, "_oh", SimpleNamespace(
            analyse_vendor_reply=lambda t: {"is_complete": "false", "has_quote": "false",
                                            "quote_amount": None}))
        assert mon.detect_completion("whatever") is False
        assert mon.detect_quote("whatever") == (False, None)


# ── Item 3: draft first, state second; one thread scanned once ──────────────

QUOTE_REPLY = "Quote for the board and labor: total cost $1,240.00. Please approve."


class TestStateFollowsTheSideEffect:
    def test_failed_approval_draft_leaves_the_ticket_untouched_and_retryable(self, mon):
        conn, gmail = FakeConn(), FakeGmail(_thread(QUOTE_REPLY), fail_draft=True)
        inc = _ticket(146)
        sig = mon.scan_thread(gmail, conn, inc, CONFIG)
        assert sig["quote_detected"] is True
        assert sig["draft_failures"], "the failure must be reported to the run"
        assert conn.tracker_updates() == [], \
            "quote_amount_usd / last_vendor_reply_at written before the draft = never retried"
        # the next run, with Gmail healthy, finishes the job from the same state
        gmail2 = FakeGmail(_thread(QUOTE_REPLY))
        mon.scan_thread(gmail2, conn, inc, CONFIG)
        assert len(gmail2.drafts) == 1
        ups = conn.tracker_updates()
        assert len(ups) == 1 and "quote_amount_usd" in ups[0][0]
        assert "approval_draft_created" in ups[0][0]

    def test_six_tickets_on_one_thread_get_one_draft_and_all_six_are_updated(self, mon):
        conn, gmail = FakeConn(), FakeGmail(_thread(QUOTE_REPLY))
        tickets = [_ticket(i) for i in range(1, 7)]
        sig = mon.scan_thread(gmail, conn, tickets[0], CONFIG, siblings=tickets[1:])
        assert sig["quote_detected"] is True
        assert len(gmail.drafts) == 1
        updated = {w[1][-1] for w in conn.tracker_updates()}
        assert updated == {1, 2, 3, 4, 5, 6}

    def test_failed_thread_fetch_is_flagged_not_read_as_no_reply(self, mon):
        conn = FakeConn()
        gmail = FakeGmail(thread_error=RuntimeError("503 backend error"))
        sig = mon.scan_thread(gmail, conn, _ticket(146), CONFIG)
        assert sig["fetch_error"] is True and sig["replied"] is False

    def test_unsent_dispatch_draft_is_not_a_fetch_error(self, mon):
        conn = FakeConn()
        gmail = FakeGmail(thread_error=RuntimeError("404 notFound"))
        conn_recover = mon._recover_thread_id
        try:
            mon._recover_thread_id = lambda g, c, i: None
            sig = mon.scan_thread(gmail, conn, _ticket(146), CONFIG)
        finally:
            mon._recover_thread_id = conn_recover
        assert sig["fetch_error"] is False


# ── Item 4: relayed replies count; a classifier failure is not a reply ──────

class TestRelayAndClassifierFailure:
    def _relay_from(self, mon):
        domain = mon.FROM_EMAIL.split("@")[-1]
        return f"\"'Acme Pest' via Operations\" <operations@{domain}>"

    def test_reply_relayed_through_our_google_group_is_the_vendors(self, mon):
        msg = {"from": self._relay_from(mon)}
        assert mon.is_from_vendor(msg, VENDOR["dispatch_email"], VENDOR) is True
        # Without the vendor row the old rule (our domain = us) still holds.
        assert mon.is_from_vendor(msg, VENDOR["dispatch_email"]) is False

    def test_our_own_mail_from_the_group_is_still_not_the_vendor(self, mon):
        domain = mon.FROM_EMAIL.split("@")[-1]
        msg = {"from": f"Operations <operations@{domain}>"}
        assert mon.is_from_vendor(msg, VENDOR["dispatch_email"], VENDOR) is False

    def test_relayed_reply_advances_the_reply_clock(self, mon):
        conn = FakeConn()
        thread = _thread("Crew is on site Monday.", reply_from=self._relay_from(mon))
        sig = mon.scan_thread(FakeGmail(thread), conn, _ticket(146), CONFIG)
        assert sig["replied"] is True
        assert any("last_vendor_reply_at" in w[0] for w in conn.tracker_updates())

    def test_classifier_outage_is_unknown_and_leaves_the_clock_alone(self, mon, monkeypatch):
        monkeypatch.undo()                      # drop the autouse stub
        monkeypatch.setattr(mon, "_LLM_OK", False)

        def boom(*a, **k):
            raise RuntimeError("gemini 503")
        monkeypatch.setattr(mon, "call_gemini_json", boom)
        assert mon.classify_vendor_reply("Out of office until Monday", CONFIG) == "unknown"
        conn = FakeConn()
        sig = mon.scan_thread(FakeGmail(_thread("Out of office until Monday.")),
                              conn, _ticket(146), CONFIG)
        assert sig["replied"] is False and sig["unknown_count"] == 1
        assert conn.tracker_updates() == []

    def test_malformed_classifier_answer_is_unknown(self, mon, monkeypatch):
        monkeypatch.undo()
        monkeypatch.setattr(mon, "call_gemini_json", lambda *a, **k: ["acknowledged"])
        assert mon.classify_vendor_reply("hello", CONFIG) == "unknown"
