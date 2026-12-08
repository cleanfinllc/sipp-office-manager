"""Automatic sending of O&M ticket mail and PPA invoices (2026-12-08).

The tenant moved from reviewed drafts to sending. What these tests pin:

- the decision is CONFIG per flow (``company-profile.outbound_email``), and
  the template / a missing key is "draft";
- every vendor/offtaker email carries the configured From and signature;
- an external send is never prefixed ``SIPP - `` and never allowlisted;
- a send is recorded intent-first, and a crash is resolved from Sent mail —
  adopted when there, re-sent only when Sent was searched and it is absent,
  refused when the search fails. A vendor is never mailed twice on a guess;
- what the platform doubts is still held as a draft: a FLAGGED dispatch
  review, a flagged PPA invoice, an uptime billing issue, unknown uptime.
"""
from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from core import db_items  # noqa: E402
from core.outbound_mail import outbound_settings, sign  # noqa: E402
from test_om_dispatch_and_drafts import (  # noqa: E402
    KW, VENDOR, LogConn, Provider, _inc)

SENDING = dict(from_name="Operations", from_email="ops@example.com",
               signature="Operations Team\nph: 555-0100\nemail: ops@example.com",
               delivery={"om_vendor": "send", "om_admin_notice": "send",
                         "ppa_invoice": "send"})


class SendingProvider(Provider):
    """A mailbox that can also send, and search what it sent."""

    def __init__(self, send_fail=False, search_fail=False, **kw):
        super().__init__(**kw)
        self.sent: list[SimpleNamespace] = []
        self.send_fail = send_fail
        self.search_fail = search_fail
        self.accept_then_fail = False
        self.kwargs: list[dict] = []

    def send_external(self, to, subject, body, **kw):
        self.kwargs.append(dict(kw, to=to, subject=subject, body=body))
        if self.send_fail:
            raise RuntimeError("gmail 503")
        m = SimpleNamespace(message_id=f"s{len(self.sent) + 1}",
                            thread_id=f"t{len(self.sent) + 1}", subject=subject)
        self.sent.append(m)
        if self.accept_then_fail:
            raise TimeoutError("response lost")     # Gmail accepted it anyway
        return m

    def send_message(self, to, subject, body, **kw):
        self.kwargs.append(dict(kw, to=to, subject=subject, body=body))
        m = SimpleNamespace(message_id=f"n{len(self.sent) + 1}", thread_id="",
                            subject=subject)
        self.sent.append(m)
        return m.message_id

    def fetch_messages(self, query="", max_results=10, folder_scope="default", **kw):
        assert folder_scope == "sent"
        if self.search_fail:
            raise RuntimeError("search unavailable")
        return SimpleNamespace(messages=list(self.sent))


# ── config ──────────────────────────────────────────────────────────────────

def test_template_and_missing_config_draft_everything():
    import json
    tpl = json.loads((ROOT / "config" / "company-profile.json").read_text())
    for s in (outbound_settings(tpl), outbound_settings({})):
        assert all(s.mode(f) == "draft" for f in ("om_vendor", "om_admin_notice",
                                                  "ppa_invoice"))
        assert s.from_header is None and s.signature == "", \
            "a CHANGE_ME placeholder must never become a From or a signature"


def test_only_an_explicit_send_sends(outbound):
    outbound(delivery={"om_vendor": "SEND", "ppa_invoice": "yes"})
    s = outbound_settings()
    assert s.sends("om_vendor") and not s.sends("ppa_invoice")
    assert not s.sends("om_admin_notice")
    with pytest.raises(ValueError):
        s.mode("ar_reminder")


def test_from_header_and_signature(outbound):
    outbound(**SENDING)
    s = outbound_settings()
    assert s.from_header == "Operations <ops@example.com>"
    once = sign("Hello", s)
    assert once.endswith(SENDING["signature"] + "\n")
    assert sign(once, s) == once, "signing is idempotent"


# ── deliver_once: the send ledger ───────────────────────────────────────────

def test_send_is_recorded_intent_first_with_real_thread(outbound):
    outbound(**SENDING)
    conn, prov = LogConn(), SendingProvider()
    statuses = []
    orig = prov.send_external

    def spy(*a, **k):
        statuses.append(conn.log[-1]["status"])
        return orig(*a, **k)
    prov.send_external = spy
    out = db_items.deliver_once(conn, prov, 153, "dispatch_draft", how="send", **KW)
    assert statuses == ["send_pending"]
    assert conn.log[0]["status"] == "sent" and conn.log[0]["gmail_message_id"] == "s1"
    assert out.sent and out.thread_id == "t1" and out.draft_id is None
    assert not prov.drafts
    kw = prov.kwargs[0]
    assert kw["from_addr"] == "Operations <ops@example.com>"
    assert kw["body"].endswith(SENDING["signature"] + "\n")
    assert not kw["subject"].startswith("SIPP"), "external mail is never prefixed"


def test_a_send_that_raised_but_left_is_adopted_not_resent(outbound):
    outbound(**SENDING)
    conn, prov = LogConn(), SendingProvider()
    prov.accept_then_fail = True
    with pytest.raises(TimeoutError):
        db_items.deliver_once(conn, prov, 153, "dispatch_draft", how="send", **KW)
    assert conn.log[0]["status"] == "send_pending", "never marked failed on a guess"
    prov.accept_then_fail = False
    out = db_items.deliver_once(conn, prov, 153, "dispatch_draft", how="send", **KW)
    assert len(prov.sent) == 1, "the vendor got exactly one email"
    assert out.created is False and out.sent and conn.log[0]["status"] == "sent"


def test_a_send_absent_from_sent_mail_is_sent_again(outbound):
    outbound(**SENDING)
    conn, prov = LogConn(), SendingProvider(send_fail=True)
    with pytest.raises(RuntimeError):
        db_items.deliver_once(conn, prov, 153, "dispatch_draft", how="send", **KW)
    prov.send_fail = False
    out = db_items.deliver_once(conn, prov, 153, "dispatch_draft", how="send", **KW)
    assert len(prov.sent) == 1 and out.created
    assert [r["status"] for r in conn.log] == ["send_failed", "sent"]


def test_an_unsearchable_sent_folder_refuses(outbound):
    outbound(**SENDING)
    conn, prov = LogConn(), SendingProvider(send_fail=True)
    with pytest.raises(RuntimeError):
        db_items.deliver_once(conn, prov, 153, "dispatch_draft", how="send", **KW)
    prov.send_fail, prov.search_fail = False, True
    with pytest.raises(db_items.DraftPendingError, match="Sent mail"):
        db_items.deliver_once(conn, prov, 153, "dispatch_draft", how="send", **KW)
    assert not prov.sent


def test_notify_is_internal_prefixed_and_unsigned(outbound, monkeypatch):
    outbound(**SENDING)
    monkeypatch.setattr("core.email_subject.internal_subject_prefix", lambda: "SIPP - ")
    conn, prov = LogConn(), SendingProvider()
    out = db_items.deliver_once(conn, prov, 153, "approval_draft", how="notify",
                                sign_body=False, **KW)
    kw = prov.kwargs[0]
    assert kw["subject"].startswith("SIPP - ") and "from_addr" not in kw
    assert SENDING["signature"] not in kw["body"]
    assert out.sent and conn.log[0]["subject"].startswith("SIPP - ")


def test_drafts_also_carry_the_outbound_from_and_signature(outbound):
    outbound(**{**SENDING, "delivery": {}})
    conn = LogConn()
    seen = {}

    class P(Provider):
        def create_draft(self, to, subject, body, **kw):
            seen.update(kw, body=body)
            return super().create_draft(to, subject, body, **kw)
    db_items.create_draft_once(conn, P(), 153, "dispatch_draft", **KW)
    assert seen["from_addr"] == "Operations <ops@example.com>"
    assert seen["body"].endswith(SENDING["signature"] + "\n")


# ── Gmail transport ─────────────────────────────────────────────────────────

def test_gmail_send_external_is_unprefixed_unallowlisted_with_cc_and_thread(monkeypatch):
    from core.providers.mail.gmail_provider import GmailProvider
    monkeypatch.setenv("SIPP_MAIL_ALLOWLIST", "admin@example.com")
    sent = []

    class Req:
        def __init__(self, r): self.r = r
        def execute(self): return self.r

    class Msgs:
        def send(self, userId="me", body=None):
            sent.append(body)
            return Req({"id": "m9", "threadId": "th9"})

    svc = SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: Msgs()))
    out = GmailProvider(service=svc).send_external(
        to="vendor@elsewhere.example", subject="O&M Dispatch — Pine Hollow",
        body="hi", cc=["acct@example.com"], from_addr="Operations <ops@example.com>")
    from email import message_from_bytes
    from email.header import decode_header, make_header
    msg = message_from_bytes(base64.urlsafe_b64decode(sent[0]["raw"] + "=="))
    assert str(make_header(decode_header(msg["Subject"]))) == "O&M Dispatch — Pine Hollow"
    assert msg["Cc"] == "acct@example.com"
    assert msg["From"] == "Operations <ops@example.com>"
    assert (out.message_id, out.thread_id) == ("m9", "th9")


# ── O&M dispatch ────────────────────────────────────────────────────────────

@pytest.fixture
def hp(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "dispatch3_autosend", ROOT / "modules" / "om-manager" / "scripts" / "3-dispatch.py")
    d = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(d)
    d.HEALTH.__init__("om_dispatch")
    monkeypatch.setattr(d, "_subject_prefix", lambda cfg: "")
    monkeypatch.setattr(d, "_llm_opening", lambda *a, **k: "Hello.")
    monkeypatch.setattr(d, "find_vendor_for_incident", lambda conn, inc: VENDOR)
    monkeypatch.setattr(d, "get_site_details", lambda conn, inc: (None, None))
    monkeypatch.setattr(d, "_open_visit_tickets", lambda *a, **k: [])
    monkeypatch.setattr(d, "_review_visit", lambda *a, **k: None)
    return d


def _thread_of(conn):
    for sql, params in conn.writes:
        if "'DISPATCHED'" in sql:
            return params[1]


def test_dispatch_sends_and_stores_the_real_thread(hp, outbound):
    outbound(**SENDING)
    conn, prov = LogConn(incidents=[_inc(1)]), SendingProvider()
    assert hp.dispatch_high_priority(prov, conn, {"mode": "production"}) == 1
    assert len(prov.sent) == 1 and not prov.drafts
    assert _thread_of(conn) == "t1", "a sent dispatch is a live thread, not a draft id"
    body = prov.kwargs[0]["body"]
    assert "Contact: ops@example.com" in body and body.rstrip().endswith("ops@example.com")
    assert hp._exit_code(True) == 0


def test_a_flagged_visit_is_held_as_a_draft(hp, outbound, monkeypatch):
    outbound(**SENDING)
    monkeypatch.setattr(hp, "_review_visit",
                        lambda *a, **k: {"ok": False, "flags": [{"type": "trade_mismatch",
                                                                  "detail": "x"}]})
    monkeypatch.setattr(hp, "_log_review", lambda *a, **k: None)
    conn, prov = LogConn(incidents=[_inc(1)]), SendingProvider()
    hp.dispatch_high_priority(prov, conn, {"mode": "production"})
    assert not prov.sent and len(prov.drafts) == 1
    assert _thread_of(conn) == "r-1"


def test_draft_mode_is_unchanged(hp):
    conn, prov = LogConn(incidents=[_inc(1)]), SendingProvider()
    hp.dispatch_high_priority(prov, conn, {"mode": "production"})
    assert not prov.sent and len(prov.drafts) == 1


# ── PPA invoices ────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def ppa():
    spec = importlib.util.spec_from_file_location(
        "ppa3_autosend",
        ROOT / "modules" / "ppa-invoicing" / "scripts" / "3-download-and-send-invoices.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("analysis,issues,cover,held", [
    ({"ok": True}, [], {"A LLC"}, None),
    ({"ok": False, "issue_labels": ["WRONG_TOTAL"]}, [], {"A LLC"}, "PDF flagged"),
    ({"ok": True}, [{"llc": "A LLC", "site": "S"}], {"A LLC"}, "uptime billing issue"),
    ({"ok": True}, [{"llc": "B LLC", "site": "S"}], {"A LLC", "B LLC"}, None),
    ({"ok": True}, None, None, "unreadable"),
    ({"ok": True}, [], {"B LLC"}, "no uptime data"),
])
def test_ppa_hold_rule(ppa, analysis, issues, cover, held):
    why = ppa.send_hold_reason("A LLC", analysis, issues, cover)
    assert (why is None) if held is None else (held in why)


def test_ppa_message_uses_outbound_from_and_signature(ppa, outbound, tmp_path):
    outbound(**SENDING)
    from datetime import date
    pdf = tmp_path / "inv.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    llc = {"subject_template": "PPA Invoice {month} {year}", "contact_name": "Pat",
           "to": ["ap@offtaker.example"], "cc": ["books@example.com"]}
    cfg = {"body_template": "Dear {contact_name},\n\nAttached.\n\nBest regards,\n\n{signature}"}
    parts = ppa._mime_parts(ppa.compose_email("A LLC", llc, cfg, [pdf], date(2026, 11, 1)))
    assert parts["from_addr"] == "Operations <ops@example.com>"
    assert parts["body"].rstrip().endswith("email: ops@example.com")
    assert parts["cc"] == ["books@example.com"] and len(parts["attachments"]) == 1


# --- Internal reports go to the notification address, not the admin identity ---

def test_internal_report_to_prefers_notification_email():
    from core.mail_recipients import internal_report_greeting, internal_report_to
    prof = {"admin_email": "me@example.com", "notification_email": "ops@example.com",
            "admin_name": "Pat", "notification_name": "Operations Team"}
    assert internal_report_to(prof) == "ops@example.com"
    assert internal_report_greeting(prof) == "Operations Team"
    assert internal_report_to({"admin_email": "me@example.com"}) == "me@example.com"
    assert internal_report_to({"admin_email": "me@example.com",
                               "notification_email": "CHANGE_ME@example.com"}) \
        == "me@example.com"
    assert internal_report_greeting({"admin_name": "Pat"}) == "Pat"


# Senders that used to address their report to admin_email itself. admin_email
# is an identity (delegated mailbox fallback); notification_email is where a
# report goes — and may be a shared group (two operators approve quotes).
_REPORT_SENDERS = (
    "modules/file-renamer/rename-workflow.py",
    "modules/bank-downloader/scripts/run-monthly.py",
    "modules/ar-checker/scripts/run-ar-check.py",
    "modules/cash-management/scripts/3-email-report.py",
    "modules/om-manager/scripts/4-monitor-threads.py",
    "core/om_agent/executor.py",
)


@pytest.mark.parametrize("rel", _REPORT_SENDERS)
def test_report_senders_resolve_the_recipient_through_notification_email(rel):
    import re
    src = (ROOT / rel).read_text(encoding="utf-8")
    assert "internal_report_to" in src, rel
    hard_wired = re.findall(
        r'^\s*(?:NOTIFY_EMAIL|REPORT_TO|notify_email|NOTICE_TO)\s*=.*admin_email',
        src, flags=re.M)
    assert not hard_wired, (rel, hard_wired)


def test_quote_approval_notice_goes_to_the_notification_address(monkeypatch):
    monkeypatch.setattr("core.mail_recipients.get_config",
                        lambda name=None: {"admin_email": "me@example.com",
                                           "notification_email": "ops@example.com"}
                        if name == "company-profile" else {})
    from core.mail_recipients import internal_report_to
    assert internal_report_to() == "ops@example.com"
    src = (ROOT / "modules/om-manager/scripts/4-monitor-threads.py").read_text()
    assert src.count("to=NOTICE_TO, subject=subj") == 2
    assert "to=FROM_EMAIL, subject=subj" not in src
