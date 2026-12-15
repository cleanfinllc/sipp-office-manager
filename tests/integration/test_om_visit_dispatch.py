"""One open visit per (site, vendor) — dispatch, add-on, escalation, review.

Measured in production (dispatch_log, Pine Hollow):
- 2026-10-01: inverters 2.7 and 2.8, same site, same vendor, same run -> two
  drafts, because the old key also required the same fault text and day.
- 2026-08-03..09-03: six Vegetation/Pest tickets raised on different days each
  got their own dispatch draft AND their own escalation draft.
- 2026-08-03: #234/#236 shared one dispatch email but got two escalations.
- Tickets drafted together lost their thread id: recovery updated one ticket
  and cleared the rest to NULL, and nothing retried.

Runs against real Postgres — the visit lookup and the bookkeeping are SQL.
The mail provider is a fake that records drafts (vendor mail is drafts only).
"""
from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "modules" / "om-manager" / "scripts"


def _load(name, filename):
    for p in (str(ROOT), str(SCRIPTS)):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def d3():
    return _load("dispatch3_visits", "3-dispatch.py")


class _Mail:
    """Records drafts; a draft id is Gmail-shaped (r<signed int>)."""

    def __init__(self, sent_threads=None):
        self.drafts: list = []
        self.sent_threads = sent_threads or {}

    def create_draft(self, to, subject, body, **_k):
        n = len(self.drafts) + 1
        self.drafts.append({"to": to, "subject": subject, "body": body})
        return SimpleNamespace(draft_id=f"r-{9000 + n}", message_id=f"m{n}")

    def get_thread(self, thread_id):
        raise RuntimeError("HttpError 400: Invalid id value")

    def fetch_messages(self, query="", **_k):
        for subj, tid in self.sent_threads.items():
            if subj in query:
                return SimpleNamespace(messages=[SimpleNamespace(thread_id=tid)],
                                       next_page_token=None)
        return SimpleNamespace(messages=[], next_page_token=None)


@pytest.fixture()
def env(d3, monkeypatch):
    from db.connection import get_connection
    try:
        conn = get_connection("om")
    except Exception as exc:  # pragma: no cover - environment gate
        pytest.skip(f"om database unreachable: {exc}")
    tag = uuid.uuid4().hex[:8]
    site_id = conn.execute(
        "INSERT INTO site_registry (project_co, short_name) VALUES (?, ?) "
        "RETURNING site_id", (f"ZZ Visit LLC {tag}", f"zzvisit{tag}")).fetchone()["site_id"]
    om = conn.execute(
        "INSERT INTO vendor_contacts (company_name, specialty, dispatch_email, contact_name) "
        "VALUES (?, 'O&M/Service', 'om@example.com', 'Olive Ops') RETURNING vendor_id",
        (f"ZZ O&M {tag}",)).fetchone()["vendor_id"]
    pest = conn.execute(
        "INSERT INTO vendor_contacts (company_name, specialty, dispatch_email, contact_name) "
        "VALUES (?, 'Vegetation/Pest Control', 'pest@example.com', 'Pat Pest') "
        "RETURNING vendor_id", (f"ZZ Pest {tag}",)).fetchone()["vendor_id"]
    conn.execute("INSERT INTO vendor_site_assignments (vendor_id, site_id, primary_vendor) "
                 "VALUES (?, ?, 1)", (om, site_id))
    conn.execute("INSERT INTO vendor_site_assignments (vendor_id, site_id, primary_vendor) "
                 "VALUES (?, ?, 0)", (pest, site_id))
    conn.commit()

    monkeypatch.setattr(d3, "_llm_opening", lambda *a, **k: "Hello.")
    monkeypatch.setattr(d3, "_review_visit", lambda *a, **k: {"ok": True, "flags": []}, raising=False)

    e = SimpleNamespace(conn=conn, site_id=site_id, om=om, pest=pest, tag=tag,
                        site=f"ZZ Visit Site {tag}")
    yield e

    ids = [r["incident_id"] for r in conn.execute(
        "SELECT incident_id FROM incident_tracker WHERE site_id = ?", (site_id,)).fetchall()]
    if ids:
        conn.execute("DELETE FROM dispatch_log WHERE incident_id = ANY(?)", (ids,))
        conn.execute("DELETE FROM incident_tracker WHERE incident_id = ANY(?)", (ids,))
    conn.execute("DELETE FROM vendor_site_assignments WHERE site_id = ?", (site_id,))
    conn.execute("DELETE FROM vendor_contacts WHERE vendor_id IN (?, ?)", (om, pest))
    conn.execute("DELETE FROM site_registry WHERE site_id = ?", (site_id,))
    conn.commit()
    conn.close()


def _ticket(e, device, fault, day, status="MONITORING", priority="HIGH_PRIORITY",
            vendor_id=None, thread=None, escalate=0, origin="alsoenergy", category=None):
    row = e.conn.execute("""
        INSERT INTO incident_tracker
            (ae_site_name, ae_inverter_name, site_id, device_type, fault_type,
             fault_details, detected_at, status, priority, vendor_id,
             gmail_thread_id, escalation_draft_created, origin, work_category,
             dispatch_email_sent_at)
        VALUES (?, ?, ?, 'inverter', ?, '', ?, ?, ?, ?, ?, ?, ?, ?,
                CASE WHEN ? = 'DISPATCHED' THEN NOW() - INTERVAL '5 days' END)
        RETURNING incident_id
    """, (e.site, device, e.site_id, fault, day, status, priority, vendor_id,
          thread, escalate, origin, category, status)).fetchone()
    e.conn.commit()
    return row["incident_id"]


def _row(e, iid):
    return e.conn.execute("SELECT * FROM incident_tracker WHERE incident_id = ?",
                          (iid,)).fetchone()


def _actions(e, iid):
    return [r["action"] for r in e.conn.execute(
        "SELECT action FROM dispatch_log WHERE incident_id = ? ORDER BY log_id", (iid,))]


CFG = {"mode": "production"}


def test_different_fault_and_day_same_vendor_is_one_draft(d3, env):
    a = _ticket(env, "Inverter - 2.8", "491 - SolarEdge", "2026-06-18")
    b = _ticket(env, "Inverter - 2.7", "Underperforming", "2026-08-13")
    mail = _Mail()
    d3.dispatch_high_priority(mail, env.conn, CFG)
    ours = [x for x in mail.drafts if env.site in x["subject"]]
    assert len(ours) == 1
    assert "2 units" in ours[0]["subject"] and "multiple issues" in ours[0]["subject"]
    ra, rb = _row(env, a), _row(env, b)
    assert ra["status"] == rb["status"] == "DISPATCHED"
    assert ra["gmail_thread_id"] == rb["gmail_thread_id"] is not None
    assert _actions(env, a) == _actions(env, b) == ["dispatch_draft"]


def test_new_issue_attaches_to_the_open_visit(d3, env):
    open_t = _ticket(env, "Inverter - 2.8", "491 - SolarEdge", "2026-06-18",
                     status="DISPATCHED", vendor_id=env.om, thread="r-1")
    new_t = _ticket(env, "Inverter - 2.5", "Non-Working", "2026-10-01")
    mail = _Mail()
    d3.dispatch_high_priority(mail, env.conn, CFG)
    ours = [x for x in mail.drafts if env.site in x["subject"]]
    assert len(ours) == 1
    assert "ADD TO OPEN VISIT" in ours[0]["subject"]
    assert f"TKT-{open_t:05d}" in ours[0]["body"]
    assert _actions(env, new_t) == ["visit_addon_draft"]
    assert _row(env, new_t)["status"] == "DISPATCHED"
    assert _row(env, open_t)["gmail_thread_id"] == "r-1"      # untouched


def test_open_visit_with_another_vendor_is_not_an_addon(d3, env):
    _ticket(env, "SITE", "Wasps", "2026-09-01", status="DISPATCHED",
            vendor_id=env.pest, thread="r-2", origin="vendor_email",
            category="Vegetation/Pest Control")
    new_t = _ticket(env, "Inverter - 2.5", "Non-Working", "2026-10-01")
    mail = _Mail()
    d3.dispatch_high_priority(mail, env.conn, CFG)
    ours = [x for x in mail.drafts if env.site in x["subject"]]
    assert len(ours) == 1 and "ADD TO OPEN VISIT" not in ours[0]["subject"]
    assert _actions(env, new_t) == ["dispatch_draft"]


class _SentMail(_Mail):
    """The dispatch was SENT: the thread holds a real (non-draft) message."""

    def __init__(self, live_thread):
        super().__init__()
        self.live_thread = live_thread

    def get_thread(self, thread_id):
        if thread_id == self.live_thread:
            return {"id": thread_id,
                    "messages": [{"id": "m0", "labelIds": ["SENT"]}]}
        return super().get_thread(thread_id)


def _pest_visit(env, thread):
    return [_ticket(env, "SITE", fault, day, status="DISPATCHED",
                    vendor_id=env.pest, thread=thread, escalate=-1,
                    origin="vendor_email", category="Vegetation/Pest Control")
            for fault, day in (("Wasps", "2026-08-03"), ("Weeds", "2026-08-06"))]


def test_one_escalation_per_visit_on_a_sent_thread(d3, env):
    live = "abcdef0123456789"
    a, b = _pest_visit(env, live)
    mail = _SentMail(live)
    d3.dispatch_escalations(mail, env.conn, CFG)
    ours = [x for x in mail.drafts if env.site in x["subject"]]
    assert len(ours) == 1
    assert f"TKT-{a:05d}" in ours[0]["subject"] and f"TKT-{b:05d}" in ours[0]["subject"]
    for iid in (a, b):
        r = _row(env, iid)
        assert r["escalation_draft_created"] == 1
        assert r["gmail_thread_id"] == live
        assert _actions(env, iid) == ["escalation_draft"]


def test_unsent_dispatch_draft_is_not_escalated_and_keeps_its_id(d3, env):
    """An unsent draft is not "no response" (3-dispatch._live_thread_state):
    the vendor has been told nothing, so no escalation — and the draft id is
    kept, because clearing it made recovery impossible once it WAS sent. This
    test asserted an escalation here until the hardening review changed the
    rule; it now pins the rule."""
    a, b = _pest_visit(env, "r-77")
    mail = _Mail()
    d3.dispatch_escalations(mail, env.conn, CFG)
    assert [x for x in mail.drafts if env.site in x["subject"]] == []
    for iid in (a, b):
        r = _row(env, iid)
        assert r["escalation_draft_created"] != 1
        assert r["gmail_thread_id"] == "r-77", "unsent draft id must not be cleared"
        assert "escalation_draft" not in _actions(env, iid)


def test_recovered_thread_reaches_every_ticket_in_the_visit(d3, env):
    from core.gmail_thread_ids import record_recovered_thread
    a = _ticket(env, "SITE", "Wasps", "2026-08-03", status="DISPATCHED",
                vendor_id=env.pest, thread="r-55")
    b = _ticket(env, "SITE", "Weeds", "2026-08-06", status="DISPATCHED",
                vendor_id=env.pest, thread="r-55")
    record_recovered_thread(env.conn, _row(env, a), "r-55", "abcdef0123456789")
    env.conn.commit()
    assert _row(env, b)["gmail_thread_id"] == "abcdef0123456789"


def test_monitor_relinks_tickets_whose_thread_was_lost(env):
    m4 = _load("monitor4_visits", "4-monitor-threads.py")
    iid = _ticket(env, "SITE", "Wasps", "2026-08-03", status="DISPATCHED",
                  vendor_id=env.pest, thread=None)
    subj = f"O&M Dispatch — {env.site} — 1 items — Wasps [2026-08-03] [TKT-{iid:05d}]"
    env.conn.execute("INSERT INTO dispatch_log (incident_id, action, mode, subject) "
                     "VALUES (?, 'dispatch_draft', 'production', ?)", (iid, subj))
    env.conn.commit()
    n = m4._relink_lost_threads(_Mail(sent_threads={subj: "0123456789abcdef"}), env.conn)
    assert n >= 1
    assert _row(env, iid)["gmail_thread_id"] == "0123456789abcdef"


def test_review_flag_is_recorded_and_never_changes_the_dispatch(d3, env, monkeypatch):
    monkeypatch.setattr(d3, "_review_visit", lambda *a, **k: {
        "ok": False, "flags": [{"type": "wrong_vendor",
                                "detail": "Inverter fault sent to pest control",
                                "suggested_vendor": "ZZ O&M"}]})
    iid = _ticket(env, "Inverter - 2.5", "Non-Working", "2026-10-01")
    mail = _Mail()
    d3.dispatch_high_priority(mail, env.conn, CFG)
    ours = [x for x in mail.drafts if env.site in x["subject"]]
    assert len(ours) == 1 and ours[0]["to"] == "om@example.com"   # unchanged
    assert "wrong_vendor" not in ours[0]["body"]                  # never shown to the vendor
    assert _actions(env, iid) == ["dispatch_draft", "review_flag"]
    r = _row(env, iid)
    assert r["vendor_id"] == env.om
    assert "DISPATCH REVIEW FLAG: wrong_vendor" in (r["notes"] or "")


def test_unavailable_review_does_not_block_the_draft(d3, env, monkeypatch):
    monkeypatch.setattr(d3, "_review_visit", lambda *a, **k: None)
    iid = _ticket(env, "Inverter - 2.5", "Non-Working", "2026-10-01")
    mail = _Mail()
    d3.dispatch_high_priority(mail, env.conn, CFG)
    assert _actions(env, iid) == ["dispatch_draft"]


def test_repeat_vendor_report_merges_into_the_open_ticket(env, monkeypatch):
    vr = _load("vendor_reports_visits", "6-vendor-reports.py")
    open_t = _ticket(env, "SITE", "Vegetation/Pest Control", "2026-08-03",
                     status="DISPATCHED", vendor_id=env.pest, thread="r-3",
                     origin="vendor_email", category="Vegetation/Pest Control")
    monkeypatch.setattr(vr, "classify", lambda *a: {
        "is_site_issue": True, "confidence": 0.95, "severity": "medium",
        "work_category": "Vegetation/Pest Control", "summary": "Wasps again",
        "site_hint": f"zzvisit{env.tag}"})
    monkeypatch.setattr(vr, "internal_domain", lambda: "")
    monkeypatch.setattr(vr, "_monitoring_domains", lambda _c: [])

    class _P:
        def fetch_messages(self, **_k):
            return SimpleNamespace(messages=[SimpleNamespace(
                message_id=f"zzdup-{env.tag}", thread_id=f"t-{env.tag}", raw={})],
                next_page_token=None)

        def get_message(self, *_a, **_k):
            return SimpleNamespace(subject="Wasps at the site again",
                                   from_="crew@example.com", body="Still wasps.")

    created = vr.scan(env.conn, _P(), days=7, min_confidence=0.6, dry_run=False)
    assert created == 0
    n = env.conn.execute("SELECT COUNT(*) AS n FROM incident_tracker WHERE site_id = ?",
                         (env.site_id,)).fetchone()["n"]
    assert n == 1
    assert "Also reported by crew@example.com" in (_row(env, open_t)["notes"] or "")
    env.conn.execute("DELETE FROM om_scan_log WHERE source_id = ?", (f"zzdup-{env.tag}",))
    env.conn.commit()
