"""7-vendor-correspondence.py — vendor mail becomes ticket evidence.

Fixtures are written from the REAL messages found in the O&M mailbox on
2026-11-09 (mailer service report, an invoice relayed through the
operations@ Google Group, a rescheduling note), never from what the parser
would like to see. The thread monitor only followed the platform's own drafts
and intake discarded everything that was not a new site issue, so Pine Hollow's
wasp work was done, invoiced and paid while nine tickets said "no vendor
reply". These tests pin the behaviour that closes that gap and the guards
that keep it from inventing evidence.
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "7-vendor-correspondence.py"
TRIAGE = ROOT / "modules" / "om-manager" / "scripts" / "2-triage.py"
RUNNER = ROOT / "modules" / "om-manager" / "scripts" / "run-om-manager.py"


def _load(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules[name] = mod
    return mod


@pytest.fixture(scope="module")
def vc():
    return _load("vendor_correspondence_under_test", SCRIPT)


# ── Fixtures: the real vendor table shape and the real messages ─────────────

VENDORS = [
    {"vendor_id": 3, "company_name": "Acme Pest", "specialty": "Vegetation/Pest Control",
     "dispatch_email": "jdoe@acmepest.example"},
    {"vendor_id": 4, "company_name": "AlsoEnergy", "specialty": "Monitoring/Software",
     "dispatch_email": "support@alsoenergy.com"},
    {"vendor_id": 5, "company_name": "Summit Solar", "specialty": "O&M/Service",
     "dispatch_email": "service@summitsolar.example"},
    {"vendor_id": 7, "company_name": "Ridgeline", "specialty": "O&M/Service",
     "dispatch_email": "pinehollow.owner@yahoo.com"},
]

SITE_PINE_HOLLOW = 5
SITE_FAIRHAVEN = 1


def _msg(message_id, subject, from_, body, date, thread_id=None):
    return SimpleNamespace(message_id=message_id, subject=subject, from_=from_,
                           body=body, date=date, thread_id=thread_id or message_id,
                           has_attachments=False, to=[], html_body="", raw={})


SERVICE_REPORT = _msg(
    "19a0000000000001",
    "Service report for Pine Hollow Grange Solar LLC c/o Acme Capital LLC on August  4, 2026",
    "Taylor Reed <conversations@svc-mailer.acmepest.example>",
    "Hello Alex, attached is the August 4, 2026 Stinging Insects, Program Initiation; "
    "Program Initiation service report for Pine Hollow Grange Solar LLC c/o Acme "
    "Capital LLC (#200001 El Prado, CA).",
    "2026-08-04T13:10:52+00:00")

INVOICE_VIA_GROUP = _msg(
    "19a0000000000002",
    "Acme Pest Invoice #2500417",
    "\"'Acme Pest' via Operations\" <operations@example-tenant.com>",
    "Please find the attached Invoice for Pine Hollow Grange Solar LLC c/o Acme "
    "Capital LLC. Thank you for your business. August 4, 2026 - Stinging Insects $500.00",
    "2026-08-05T15:04:23+00:00")

RESCHEDULE = _msg(
    "19a0000000000003",
    "Wasp Service Follow-Up // RE: Wasp Infestation - Pine Hollow",
    "John Doe <jdoe@acmepest.example>",
    "Good afternoon, I wanted to give you a quick update regarding the wasp service that "
    "was scheduled to be completed today. Unfortunately, the technician scheduled to "
    "return today had an unexpected absence. Sam will be out there Monday morning.",
    "2026-08-07T21:04:16+00:00")


class _Cur:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class FakeConn:
    """Answers the SELECTs the step issues and records every write."""

    def __init__(self, tickets, scan_log=None, evidence=None):
        self.tickets = {t["incident_id"]: dict(t) for t in tickets}
        self.scan_log = set(scan_log or [])
        self.evidence = set(evidence or [])
        self.writes: list[tuple[str, tuple]] = []
        self.commits = 0

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        low = s.lower()
        if "from vendor_contacts" in low and "dispatch_email" in low:
            return _Cur([v for v in VENDORS if v["specialty"] != "Monitoring/Software"])
        if "from site_registry" in low:
            return _Cur([
                {"site_id": SITE_PINE_HOLLOW, "project_co": "Pine Hollow Grange Solar LLC",
                 "short_name": "Pine Hollow"},
                {"site_id": SITE_FAIRHAVEN, "project_co": "Fairhaven Solar LLC",
                 "short_name": "Fairhaven"},
            ])
        if "from om_scan_log" in low:
            return _Cur([1] if params[1] in self.scan_log else [])
        if "from incident_tracker where report_message_id" in low:
            return _Cur([])
        if "from incident_evidence" in low:
            return _Cur([1] if (params[0], params[1]) in self.evidence else [])
        if low.startswith("select * from incident_tracker") and "site_id = ?" in low:
            site_id, vendor_id, specialty, cutoff = params
            rows = [t for t in self.tickets.values()
                    if t["status"] not in ("CLOSED", "RESOLVED") and t["site_id"] == site_id
                    and (t["vendor_id"] == vendor_id or t["work_category"] == specialty)
                    and t["detected_at"] <= cutoff]
            return _Cur(sorted(rows, key=lambda t: t["incident_id"]))
        if low.startswith("select * from incident_tracker") and "vendor_id = ?" in low:
            vendor_id, cutoff = params
            rows = [t for t in self.tickets.values()
                    if t["status"] not in ("CLOSED", "RESOLVED")
                    and t["vendor_id"] == vendor_id and t["detected_at"] <= cutoff]
            return _Cur(sorted(rows, key=lambda t: t["incident_id"]))
        if "select distinct ae_site_name" in low:
            return _Cur([])
        if low.startswith("insert into incident_evidence"):
            self.evidence.add((params[0], params[1]))
            self.writes.append((s, tuple(params)))
            return _Cur([])
        if low.startswith("insert into om_scan_log"):
            self.scan_log.add(params[1])
            self.writes.append((s, tuple(params)))
            return _Cur([])
        if low.startswith("update incident_tracker"):
            self.writes.append((s, tuple(params)))
            iid = params[-1] if "last_vendor_reply_at" not in low else params[1]
            t = self.tickets.get(iid)
            if t is not None:
                if "set gmail_thread_id" in low:
                    t["gmail_thread_id"] = params[0]
                if "vendor_confirmed = 1" in low:
                    t["vendor_confirmed"] = 1
                    if t["status"] in ("MONITORING", "DISPATCHED", "PARTS_PENDING"):
                        t["status"] = "VENDOR_CONFIRMED"
            return _Cur([])
        raise AssertionError(f"unexpected SQL: {s[:90]}")

    def commit(self):
        self.commits += 1


class FakeProvider:
    def __init__(self, messages, labels=None):
        self.messages = {m.message_id: m for m in messages}
        self.labels = labels if labels is not None else [{"id": "Label_42", "name": "Acme-invoice"}]
        self.queries: list[str] = []
        self.label_calls: list[tuple] = []
        self.created: list[str] = []

    def fetch_messages(self, query="", max_results=50, page_token=None, hydrate=True,
                       newer_than_days=None, folder_scope="default", **kw):
        self.queries.append(query)
        stubs = [SimpleNamespace(message_id=m.message_id, raw={"threadId": m.thread_id})
                 for m in self.messages.values()]
        return SimpleNamespace(messages=stubs, next_page_token=None)

    def get_message(self, message_id, include_body=False):
        return self.messages[message_id]

    def list_labels(self):
        return self.labels

    def create_label(self, name):
        self.created.append(name)
        lbl = {"id": f"Label_new_{len(self.created)}", "name": name}
        self.labels.append(lbl)
        return lbl

    def modify_message_labels(self, message_id, add_label_ids=None, remove_label_ids=None):
        self.label_calls.append((message_id, tuple(add_label_ids or [])))


def _ticket(iid, site_id=SITE_PINE_HOLLOW, status="DISPATCHED", vendor_id=3,
            work_category="Vegetation/Pest Control", origin="vendor_email",
            detected="2026-08-03T13:00:00", thread=None, confirmed=0,
            dispatched="2026-08-03T14:00:00"):
    return {"dispatch_email_sent_at": dispatched, "incident_id": iid, "site_id": site_id, "status": status, "vendor_id": vendor_id,
            "work_category": work_category, "origin": origin, "detected_at": detected,
            "gmail_thread_id": thread, "vendor_confirmed": confirmed, "notes": None,
            "ae_site_name": "Pine Hollow Grange Solar LLC", "fault_type": work_category}


def _classifier(answers):
    """classify() stand-in keyed by message id; records calls."""
    calls = []

    def fake(subject, sender, body, vendor_name, _answers=answers, _calls=calls):
        _calls.append(subject)
        for key, ans in _answers.items():
            if key in subject:
                return ans
        return {"kind": "other", "confidence": 0.9, "summary": subject}
    fake.calls = calls
    return fake


# ── Vendor identity ─────────────────────────────────────────────────────────

class TestMatchVendor:
    @pytest.fixture(autouse=True)
    def _vendors(self, vc):
        self.vendors = vc.load_vendors(FakeConn([]))
        self.vc = vc

    def test_monitoring_provider_is_not_a_dispatch_vendor(self):
        assert all(v["company_name"] != "AlsoEnergy" for v in self.vendors)

    def test_subdomain_of_vendor_domain_matches(self):
        """The vendor's mailer is a subdomain of acmepest.example."""
        v = self.vc.match_vendor(SERVICE_REPORT.from_, self.vendors)
        assert v and v["company_name"] == "Acme Pest"

    def test_google_group_relay_matches_on_original_name(self):
        """The address is ours; the quoted name is theirs."""
        v = self.vc.match_vendor(INVOICE_VIA_GROUP.from_, self.vendors)
        assert v and v["company_name"] == "Acme Pest"

    def test_consumer_domain_matches_exact_address_only(self):
        """Two vendors share yahoo.com; a stranger on yahoo is nobody."""
        assert self.vc.match_vendor("Someone <random@yahoo.com>", self.vendors) is None
        v = self.vc.match_vendor("Jeff <pinehollow.owner@yahoo.com>", self.vendors)
        assert v and v["company_name"] == "Ridgeline"

    def test_unknown_sender_is_none(self):
        assert self.vc.match_vendor("Marketing <news@solarpowerworld.com>", self.vendors) is None

    def test_query_uses_domain_for_companies_and_address_for_consumer_mail(self):
        q = self.vc.build_query(self.vendors)
        assert "from:acmepest.example" in q
        assert 'from:"Acme Pest"' in q           # catches the group relay
        assert "from:pinehollow.owner@yahoo.com" in q
        assert "from:yahoo.com" not in q
        assert "alsoenergy" not in q


# ── Scan: the production shapes ─────────────────────────────────────────────

class TestScan:
    @pytest.fixture(autouse=True)
    def _mod(self, vc, monkeypatch):
        self.vc = vc
        monkeypatch.setattr(vc, "ap_shares_mailbox", lambda: True)
        monkeypatch.setattr(vc, "ap_label_name", lambda: "Acme-invoice")

    def test_service_report_confirms_the_open_tickets(self, monkeypatch):
        """The Aug 4 mailer report attaches to every open Pine Hollow pest
        ticket that predates it, sets vendor_confirmed and links the thread."""
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Service report": {"kind": "service_report", "site_hint": "Pine Hollow Grange",
                               "service_date": "2026-08-04", "confidence": 0.95,
                               "summary": "Stinging insects program initiation"}}))
        conn = FakeConn([_ticket(272), _ticket(236, origin="pm_scheduled"),
                         _ticket(409, detected="2026-11-03T15:00:00")])   # later PM ticket
        prov = FakeProvider([SERVICE_REPORT])
        stats = self.vc.scan(conn, prov, days=365, min_confidence=0.6, dry_run=False)

        assert stats["linked"] == 1
        assert stats["tickets"] == {272, 236}, "the November PM ticket postdates the report"
        assert conn.tickets[272]["vendor_confirmed"] == 1
        assert conn.tickets[272]["status"] == "VENDOR_CONFIRMED"
        assert conn.tickets[272]["gmail_thread_id"] == SERVICE_REPORT.thread_id
        assert conn.tickets[409]["vendor_confirmed"] == 0
        ev = [w for w in conn.writes if w[0].startswith("INSERT INTO incident_evidence")]
        assert {w[1][0] for w in ev} == {272, 236}
        assert all(w[1][3] == "service_report" and w[1][8] == "2026-08-04" for w in ev)
        assert not prov.label_calls

    def test_invoice_is_labelled_for_ap_and_attached_without_confirming(self, monkeypatch):
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Invoice": {"kind": "invoice", "site_hint": "Pine Hollow Grange Solar LLC",
                        "invoice_number": "2500417", "amount_usd": 500.0,
                        "confidence": 0.98, "summary": "Invoice for stinging insects service"}}))
        conn = FakeConn([_ticket(272)])
        prov = FakeProvider([INVOICE_VIA_GROUP])
        stats = self.vc.scan(conn, prov, days=365, min_confidence=0.6, dry_run=False)

        assert prov.label_calls == [(INVOICE_VIA_GROUP.message_id, ("Label_42",))]
        assert stats["labelled"] == 1
        assert conn.tickets[272]["vendor_confirmed"] == 0, "an invoice is not a completion"
        ev = [w for w in conn.writes if w[0].startswith("INSERT INTO incident_evidence")]
        assert len(ev) == 1 and ev[0][1][3] == "invoice" and ev[0][1][9] == "2500417"
        assert ev[0][1][10] == 500.0

    def test_missing_ap_label_is_created(self, monkeypatch):
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Invoice": {"kind": "invoice", "site_hint": "Pine Hollow", "confidence": 0.9,
                        "summary": "inv"}}))
        prov = FakeProvider([INVOICE_VIA_GROUP], labels=[])
        self.vc.scan(FakeConn([_ticket(272)]), prov, days=30, min_confidence=0.6, dry_run=False)
        assert prov.created == ["Acme-invoice"]
        assert prov.label_calls and prov.label_calls[0][1] == ("Label_new_1",)

    def test_no_label_flag_and_dry_run_never_touch_the_mailbox(self, monkeypatch):
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Invoice": {"kind": "invoice", "site_hint": "Pine Hollow", "confidence": 0.9,
                        "summary": "inv"}}))
        for kwargs in ({"dry_run": True}, {"dry_run": False, "label_invoices": False}):
            conn = FakeConn([_ticket(272)])
            prov = FakeProvider([INVOICE_VIA_GROUP])
            self.vc.scan(conn, prov, days=30, min_confidence=0.6, **kwargs)
            assert not prov.label_calls, kwargs
            if kwargs.get("dry_run"):
                assert not conn.writes and conn.commits == 0

    def test_rescheduling_note_links_thread_but_does_not_confirm(self, monkeypatch):
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Follow-Up": {"kind": "scheduling", "site_hint": "Pine Hollow", "confidence": 0.9,
                          "summary": "Tech absent; Sam out Monday 7am"}}))
        conn = FakeConn([_ticket(313)])
        self.vc.scan(conn, FakeProvider([RESCHEDULE]), days=365, min_confidence=0.6,
                     dry_run=False)
        assert conn.tickets[313]["vendor_confirmed"] == 0
        assert conn.tickets[313]["status"] == "DISPATCHED"
        assert conn.tickets[313]["gmail_thread_id"] == RESCHEDULE.thread_id

    def test_message_without_open_ticket_is_recorded_not_invented(self, monkeypatch):
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Service report": {"kind": "service_report", "site_hint": "Pine Hollow",
                               "service_date": "2026-08-04", "confidence": 0.95, "summary": "x"}}))
        conn = FakeConn([_ticket(50, site_id=SITE_FAIRHAVEN)])       # wrong site
        stats = self.vc.scan(conn, FakeProvider([SERVICE_REPORT]), days=365,
                             min_confidence=0.6, dry_run=False)
        assert stats["no_ticket"] == 1
        assert not [w for w in conn.writes if "incident_evidence" in w[0]]
        log = [w for w in conn.writes if w[0].startswith("INSERT INTO om_scan_log")]
        assert log and log[0][1][3] == "no_ticket"

    def test_unlocated_message_with_tickets_at_two_sites_is_left_alone(self, monkeypatch):
        """No site in the message and the vendor is open at two sites: a guess
        would attach evidence to the wrong job."""
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Follow-Up": {"kind": "completion", "site_hint": "", "confidence": 0.9,
                          "summary": "all clear"}}))
        msg = _msg("m1", "Follow-Up", RESCHEDULE.from_, "All clear now.", "2026-09-01T10:00:00")
        conn = FakeConn([_ticket(1, site_id=SITE_PINE_HOLLOW), _ticket(2, site_id=SITE_FAIRHAVEN)])
        stats = self.vc.scan(conn, FakeProvider([msg]), days=365, min_confidence=0.6,
                             dry_run=False)
        assert stats["no_ticket"] == 1
        assert conn.tickets[1]["vendor_confirmed"] == 0 and conn.tickets[2]["vendor_confirmed"] == 0

    def test_already_classified_message_is_not_sent_to_the_model_again(self, monkeypatch):
        fake = _classifier({})
        monkeypatch.setattr(self.vc, "classify", fake)
        conn = FakeConn([_ticket(272)], scan_log={SERVICE_REPORT.message_id})
        stats = self.vc.scan(conn, FakeProvider([SERVICE_REPORT]), days=365,
                             min_confidence=0.6, dry_run=False)
        assert stats["seen"] == 1 and fake.calls == []

    def test_failed_classification_is_not_a_verdict(self, monkeypatch):
        monkeypatch.setattr(self.vc, "classify", lambda *a, **k: None)
        conn = FakeConn([_ticket(272)])
        self.vc.scan(conn, FakeProvider([SERVICE_REPORT]), days=365, min_confidence=0.6,
                     dry_run=False)
        assert not [w for w in conn.writes if w[0].startswith("INSERT INTO om_scan_log")], \
            "a failed call must be retried next run, not recorded"

    def test_evidence_is_applied_once_per_ticket_and_message(self, monkeypatch):
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Service report": {"kind": "service_report", "site_hint": "Pine Hollow",
                               "service_date": "2026-08-04", "confidence": 0.95, "summary": "x"}}))
        conn = FakeConn([_ticket(272)], evidence={(272, SERVICE_REPORT.message_id)})
        self.vc.scan(conn, FakeProvider([SERVICE_REPORT]), days=365, min_confidence=0.6,
                     dry_run=False)
        assert conn.tickets[272]["vendor_confirmed"] == 0
        assert not [w for w in conn.writes if w[0].startswith("UPDATE incident_tracker")]

    def test_non_vendor_mail_is_recorded_and_skipped(self, monkeypatch):
        fake = _classifier({})
        monkeypatch.setattr(self.vc, "classify", fake)
        msg = _msg("m9", "Top Products", "Solar Power World <news@solarpowerworld.com>",
                   "marketing", "2026-11-01T10:00:00")
        conn = FakeConn([_ticket(272)])
        stats = self.vc.scan(conn, FakeProvider([msg]), days=30, min_confidence=0.6,
                             dry_run=False)
        assert stats["not_vendor"] == 1 and fake.calls == []


class TestConfirmationNeedsDispatchBeforeMessage:
    """WS5-1 [P]: tickets 153/258/259/260/325 were confirmed by service reports
    dated BEFORE their dispatch date."""

    @pytest.fixture(autouse=True)
    def _mod(self, vc, monkeypatch):
        self.vc = vc
        monkeypatch.setattr(vc, "ap_shares_mailbox", lambda: True)
        monkeypatch.setattr(vc, "ap_label_name", lambda: "Acme-invoice")
        monkeypatch.setattr(vc, "classify", _classifier({
            "Service report": {"kind": "service_report", "site_hint": "Pine Hollow",
                               "service_date": "2026-08-04", "confidence": 0.95,
                               "summary": "Stinging insects"}}))

    def _scan(self, tickets):
        conn = FakeConn(tickets)
        self.vc.scan(conn, FakeProvider([SERVICE_REPORT]), days=365,
                     min_confidence=0.6, dry_run=False)
        return conn

    def test_report_older_than_dispatch_records_evidence_and_confirms_nothing(self):
        # detected before the report (so it is a candidate), dispatched after it
        conn = self._scan([_ticket(153, dispatched="2026-08-20T09:00:00")])
        assert conn.tickets[153]["vendor_confirmed"] == 0
        assert conn.tickets[153]["status"] == "DISPATCHED"
        assert [w for w in conn.writes if w[0].startswith("INSERT INTO incident_evidence")]

    def test_ticket_with_no_recorded_dispatch_is_not_confirmed(self):
        conn = self._scan([_ticket(154, dispatched=None)])
        assert conn.tickets[154]["vendor_confirmed"] == 0

    def test_dispatched_ticket_confirms_but_monitoring_ticket_never_does(self):
        conn = self._scan([
            _ticket(1, status="DISPATCHED"),
            _ticket(2, status="MONITORING", dispatched=None)])
        assert conn.tickets[1]["status"] == "VENDOR_CONFIRMED"
        assert conn.tickets[2]["status"] == "MONITORING", \
            "Action 1 selects MONITORING only: promoting it would skip dispatch"
        assert conn.tickets[2]["vendor_confirmed"] == 0
        assert {w[1][0] for w in conn.writes
                if w[0].startswith("INSERT INTO incident_evidence")} == {1, 2}

    def test_several_telemetry_candidates_get_evidence_only(self):
        conn = self._scan([_ticket(10, origin="alsoenergy"), _ticket(11, origin="alsoenergy"),
                           _ticket(12, origin="vendor_email")])
        assert conn.tickets[10]["vendor_confirmed"] == 0
        assert conn.tickets[11]["vendor_confirmed"] == 0
        assert conn.tickets[12]["vendor_confirmed"] == 1

    def test_single_telemetry_candidate_still_confirms(self):
        conn = self._scan([_ticket(10, origin="alsoenergy")])
        assert conn.tickets[10]["vendor_confirmed"] == 1


# ── Triage Check 4: vendor-confirmed site work reaches PENDING_CLOSEOUT ─────

class _TriageConn:
    def __init__(self, tickets):
        self.tickets = tickets
        self.writes: list[tuple[str, tuple]] = []

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        low = s.lower()
        if low.startswith("select"):
            if "priority is null" in low and "ae_normal_at is not null" in low:
                return _Cur([])
            if low.startswith("select status, dispatch_email_sent_at"):
                # core.incident_state.transition re-reads the live status.
                return _Cur([t for t in self.tickets if t["incident_id"] == params[0]])
            if "vendor_confirmed = 1" in low and "origin" in low:
                return _Cur([t for t in self.tickets
                             if t["vendor_confirmed"] == 1
                             and (t["origin"] or "alsoenergy") in ("vendor_email", "pm_scheduled")
                             and t["status"] in ("MONITORING", "DISPATCHED",
                                                 "VENDOR_CONFIRMED", "PARTS_PENDING")])
            if "vendor_confirmed = 1" in low:
                return _Cur([t for t in self.tickets
                             if t["vendor_confirmed"] == 1 and t.get("ae_normal_at")])
            if "vendor_confirmed = 0" in low:
                return _Cur([])
            raise AssertionError(f"unexpected SELECT: {s[:80]}")
        self.writes.append((s, tuple(params)))
        return _Cur([])

    def commit(self):
        pass


class TestTriageCloseoutForSiteWork:
    @pytest.fixture(autouse=True)
    def _mod(self):
        self.triage = _load("om_triage_for_closeout_test", TRIAGE)

    def test_confirmed_site_ticket_goes_to_pending_closeout_and_completes_work_order(self):
        conn = _TriageConn([_ticket(236, origin="pm_scheduled", confirmed=1),
                            _ticket(272, origin="vendor_email", confirmed=1)])
        self.triage.check_closeout_conditions(conn)
        # The status now travels as a bound parameter of the D8 transition
        # function (UPDATE ... SET status = ?, ... WHERE incident_id = ?).
        status_updates = [w for w in conn.writes
                          if w[0].startswith("UPDATE incident_tracker") and "PENDING_CLOSEOUT" in w[1]]
        assert {w[1][-1] for w in status_updates} == {236, 272}
        assert all("CLOSED" not in w[1] for w in status_updates), \
            "PENDING_CLOSEOUT keeps intake's merge rule alive; CLOSED would re-ticket a late reply"
        wo = [w for w in conn.writes if w[0].startswith("UPDATE pm_work_orders")]
        assert {w[1][0] for w in wo} == {236, 272}
        assert all("'complete'" in w[0] for w in wo)

    def test_telemetry_ticket_still_needs_ae_normal(self):
        """The two-signal rule for inverter faults is untouched."""
        t = _ticket(398, origin="alsoenergy", confirmed=1, work_category=None)
        t["ae_normal_at"] = None
        conn = _TriageConn([t])
        self.triage.check_closeout_conditions(conn)
        assert not [w for w in conn.writes if "PENDING_CLOSEOUT" in w[0]]

    def test_dry_run_writes_nothing(self):
        conn = _TriageConn([_ticket(236, origin="pm_scheduled", confirmed=1)])
        self.triage.check_closeout_conditions(conn, dry_run=True)
        assert conn.writes == []


# ── Pipeline wiring ─────────────────────────────────────────────────────────

def test_runner_places_correspondence_between_intake_and_triage():
    src = RUNNER.read_text()
    i6 = src.index('"6-vendor-reports.py"')
    i7 = src.index('"7-vendor-correspondence.py"')
    i2 = src.index('"2-triage.py"')
    assert i6 < i7 < i2


def test_step_accepts_the_runner_dry_run_flag():
    src = SCRIPT.read_text()
    assert '"--dry-run"' in src


def test_pending_closeout_never_closed_by_the_step():
    """The step confirms; triage parks; a human closes."""
    src = SCRIPT.read_text()
    assert "'CLOSED'" not in src.split("def apply_effects")[1].split("def ")[0].replace(
        "('PENDING_CLOSEOUT', 'CLOSED')", "")


def _now_minus(days):
    return (datetime.now() - timedelta(days=days)).isoformat()


# ── Running the step on its own (backfill) ──────────────────────────────────

def test_runner_step_flag_selects_by_script_number():
    """`--step 2` must mean 2-triage.py whatever sits ahead of it in the list."""
    runner = _load("om_runner_under_test", RUNNER)
    assert runner.STEP_BY_NUMBER[2][0] == "2-triage.py"
    assert runner.STEP_BY_NUMBER[7][0] == "7-vendor-correspondence.py"
    assert runner.STEP_BY_NUMBER[6][0] == "6-vendor-reports.py"


def test_agent_wrapper_routes_backfill_to_the_step_with_its_window():
    from agents.om_manager import OMManagerAgent
    agent = OMManagerAgent.__new__(OMManagerAgent)
    agent.project_path = ROOT / "modules" / "om-manager"
    agent.script_path = agent.project_path / "scripts" / "run-om-manager.py"
    args = agent.build_args({"--vendor-correspondence": True, "--days": "365",
                             "--no-label": True, "--dry-run": True})
    assert agent._resolve_script().name == "7-vendor-correspondence.py"
    assert args == ["--days", "365", "--no-label", "--dry-run"]
    # Every emitted flag is one the script defines (the ap_checker lesson).
    src = SCRIPT.read_text()
    for flag in ("--days", "--no-label", "--dry-run"):
        assert f'"{flag}"' in src
    # And the default route is untouched.
    agent.build_args({})
    assert agent._resolve_script().name == "run-om-manager.py"


# ── The model's envelope is a convention; one bad message is not a run ──────

class TestResilience:
    @pytest.fixture(autouse=True)
    def _mod(self, vc, monkeypatch):
        self.vc = vc
        monkeypatch.setattr(vc, "ap_shares_mailbox", lambda: True)
        monkeypatch.setattr(vc, "ap_label_name", lambda: "Acme-invoice")

    def test_list_envelope_is_unwrapped(self, vc):
        """gemini-3.5-flash-lite answered one of ~150 backfill messages with a
        top-level list (2026-11-09) and `result.get` killed the 365-day scan."""
        assert vc._normalise_result([{"kind": "invoice", "confidence": 0.9}]) == \
            {"kind": "invoice", "confidence": 0.9}
        assert vc._normalise_result({"kind": "other"}) == {"kind": "other"}
        assert vc._normalise_result([]) is None
        assert vc._normalise_result(["not", "objects"]) is None
        assert vc._normalise_result("text") is None
        assert vc._normalise_result(None) is None

    def test_one_failing_message_does_not_stop_the_scan(self, monkeypatch, capsys):
        monkeypatch.setattr(self.vc, "classify", _classifier({
            "Service report": {"kind": "service_report", "site_hint": "Pine Hollow",
                               "service_date": "2026-08-04", "confidence": 0.95, "summary": "x"}}))
        conn = FakeConn([_ticket(272)])
        prov = FakeProvider([RESCHEDULE, SERVICE_REPORT])
        real_get = prov.get_message

        def flaky(message_id, include_body=False):
            if message_id == RESCHEDULE.message_id:
                raise RuntimeError("transient Gmail 503")
            return real_get(message_id, include_body)
        prov.get_message = flaky
        stats = self.vc.scan(conn, prov, days=365, min_confidence=0.6, dry_run=False)
        assert stats["errors"] == 1
        assert stats["linked"] == 1 and conn.tickets[272]["vendor_confirmed"] == 1
        # The failed message is NOT recorded: it must be retried next run.
        logged = {w[1][1] for w in conn.writes if w[0].startswith("INSERT INTO om_scan_log")}
        assert RESCHEDULE.message_id not in logged
        assert "failed on message" in capsys.readouterr().out
