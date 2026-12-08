"""WS5 items 5, 6 and 8 — 3-dispatch.py and core.db_items.create_draft_once.

The crash windows are reproduced with a fake connection that implements the
``dispatch_log`` statements the helper issues, and a fake mail provider that
keeps the drafts it created — so "a re-run creates no second draft" is asserted
against the drafts that actually exist, not against a mock's call count alone.
"""
from __future__ import annotations

import importlib.util
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "3-dispatch.py"

from core import db_items  # noqa: E402


@pytest.fixture(scope="module")
def dispatch():
    spec = importlib.util.spec_from_file_location("dispatch3_ws5", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Cur:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class LogConn:
    """In-memory dispatch_log + a scriptable rest-of-the-world."""

    def __init__(self, incidents=(), vendors=None, fail_final_update=False):
        self.log: list[dict] = []
        self.incidents = list(incidents)
        self.vendors = vendors or {}
        self.writes: list[tuple[str, tuple]] = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_final_update = fail_final_update
        self.extra = {}

    # -- helpers
    def by_status(self, status):
        return [r for r in self.log if r.get("status") == status]

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        low = s.lower()
        params = tuple(params)
        if low.startswith("select") and "from dispatch_log" in low and "interval" in low:
            inc, action, *statuses, _hours = params
            rows = [r for r in self.log if r["incident_id"] == inc
                    and r["action"] == action and r["status"] in statuses]
            return Cur(rows[-1:])
        if low.startswith("select") and "from dispatch_log" in low and (
                "status = ?" in low or "status in (?, ?)" in low):
            inc, action, *statuses = params
            rows = [r for r in self.log if r["incident_id"] == inc
                    and r["action"] == action and r["status"] in statuses]
            return Cur(rows[-1:])
        if low.startswith("insert into dispatch_log") and "status" in low.split("values")[0]:
            inc, action, mode, to, subject, notes, status = params
            row = {"log_id": len(self.log) + 1, "ticket_id": f"tid-{len(self.log) + 1}",
                   "incident_id": inc, "action": action, "mode": mode, "to_email": to,
                   "subject": subject, "notes": notes, "status": status,
                   "gmail_draft_id": None, "gmail_message_id": None}
            self.log.append(row)
            return Cur([row])
        if low.startswith("insert into dispatch_log"):
            inc, action, mode, to, subject, mid, did, notes = params
            row = {"log_id": len(self.log) + 1, "ticket_id": f"tid-{len(self.log) + 1}",
                   "incident_id": inc, "action": action, "subject": subject,
                   "status": None, "gmail_draft_id": did, "gmail_message_id": mid}
            self.log.append(row)
            return Cur([row])
        if low.startswith("update dispatch_log set status = ?, gmail_draft_id"):
            if self.fail_final_update:
                raise RuntimeError("connection reset")
            status, did, mid, log_id = params
            row = self.log[log_id - 1]
            row.update(status=status, gmail_draft_id=did, gmail_message_id=mid)
            return Cur()
        if low.startswith("update dispatch_log set status = ?, gmail_message_id"):
            status, mid, log_id = params
            self.log[log_id - 1].update(status=status, gmail_message_id=mid)
            return Cur()
        if low.startswith("update dispatch_log set status = ?"):
            status, log_id = params
            self.log[log_id - 1]["status"] = status
            return Cur()
        if low.startswith("select * from incident_tracker") and "status = 'monitoring'" in low:
            return Cur(self.incidents)
        if low.startswith("select * from incident_tracker") and "escalation_draft_created" in low:
            return Cur(self.incidents)
        if "from vendor_contacts where vendor_id" in low:
            return Cur([self.vendors.get(params[0])] if params[0] in self.vendors else [])
        if low.startswith("update incident_tracker") or low.startswith("update dispatch_log"):
            self.writes.append((s, params))
            return Cur()
        self.writes.append((s, params))
        for key, rows in self.extra.items():
            if key in low:
                return Cur(rows)
        return Cur()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class Provider:
    """Keeps the drafts it creates, like a mailbox."""

    def __init__(self, fail=False, can_find=True, thread=None, thread_error=None):
        self.fail = fail
        self.can_find = can_find
        self.drafts: list[SimpleNamespace] = []
        self.calls = 0
        self.status_at_call: list[str | None] = []
        self.conn = None
        self.thread = thread
        self.thread_error = thread_error

    def create_draft(self, to, subject, body, **kw):
        self.calls += 1
        if self.conn is not None:
            self.status_at_call.append(
                self.conn.log[-1]["status"] if self.conn.log else None)
        if self.fail:
            raise RuntimeError("gmail 503")
        d = SimpleNamespace(draft_id=f"r-{len(self.drafts) + 1}",
                            message_id=f"m{len(self.drafts) + 1}",
                            subject=subject, to=to)
        self.drafts.append(d)
        return d

    def find_draft(self, subject_contains):
        if not self.can_find:
            raise NotImplementedError
        for d in self.drafts:
            if subject_contains.lower() in d.subject.lower():
                return d
        return None

    def get_thread(self, thread_id):
        if self.thread_error:
            raise self.thread_error
        return self.thread


# ── create_draft_once ───────────────────────────────────────────────────────

KW = dict(to="vendor@example.com", subject="O&M Dispatch - Pine Hollow [TKT-00153]",
          body="body", mode="test")


class TestCreateDraftOnce:
    def test_intent_is_committed_before_the_draft_exists(self):
        conn, prov = LogConn(), Provider()
        prov.conn = conn
        out = db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        assert prov.status_at_call == ["draft_pending"]
        assert conn.log[0]["status"] == "draft_created"
        assert conn.log[0]["gmail_draft_id"] == out.draft_id == "r-1"
        assert conn.commits >= 2

    def test_provider_failure_marks_the_row_failed_and_allows_a_retry(self):
        conn, prov = LogConn(), Provider(fail=True)
        with pytest.raises(RuntimeError, match="503"):
            db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        assert conn.log[0]["status"] == "draft_failed"
        prov.fail = False
        db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        assert len(prov.drafts) == 1

    def test_crash_between_draft_and_record_is_detected_and_not_duplicated(self):
        conn, prov = LogConn(fail_final_update=True), Provider()
        with pytest.raises(db_items.DraftRecordError) as ei:
            db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        assert ei.value.draft_id == "r-1"            # the draft exists, and we know its id
        assert conn.log[0]["status"] == "draft_pending"   # the trace a re-run finds

        # Re-run with a healthy connection: the draft is ADOPTED, not recreated.
        conn.fail_final_update = False
        out = db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        assert len(prov.drafts) == 1 and prov.calls == 1
        assert out.created is False and out.draft_id == "r-1"
        assert conn.log[0]["status"] == "draft_created"

    def test_pending_row_with_no_findable_draft_refuses_rather_than_duplicates(self):
        conn, prov = LogConn(fail_final_update=True), Provider(can_find=False)
        with pytest.raises(db_items.DraftRecordError):
            db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        conn.fail_final_update = False
        with pytest.raises(db_items.DraftPendingError):
            db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        assert prov.calls == 1, "a second draft must not be created blind"

    def test_recorded_draft_is_reused_inside_the_window(self):
        """Crash AFTER the draft was recorded but before the caller updated its
        ticket: the ticket is re-selected next run and must not be drafted again."""
        conn, prov = LogConn(), Provider()
        db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        again = db_items.create_draft_once(conn, prov, 153, "dispatch_draft",
                                           reuse_created_within_hours=24, **KW)
        assert prov.calls == 1 and again.created is False and again.draft_id == "r-1"
        # without the window the helper drafts again (an action that may repeat)
        db_items.create_draft_once(conn, prov, 153, "dispatch_draft", **KW)
        assert prov.calls == 2


# ── item 5: dispatch drafts, failures and the exit code ─────────────────────

def _inc(iid, **kw):
    base = {"incident_id": iid, "ae_site_name": "Pine Hollow", "ae_inverter_name": f"INV {iid}",
            "fault_type": "Underperforming", "fault_details": "low", "detected_at": "2026-08-13",
            "priority": "HIGH_PRIORITY", "duration_at_detection": "3d", "site_id": 5,
            "vendor_id": 3, "work_category": None, "origin": "alsoenergy",
            "status": "MONITORING", "gmail_thread_id": None, "gmail_message_id": None,
            "dispatch_email_sent_at": None, "last_vendor_reply_at": None,
            "escalation_draft_created": 0}
    base.update(kw)
    return base


VENDOR = {"vendor_id": 3, "company_name": "Acme Pest", "specialty": "O&M/Service",
          "dispatch_email": "jdoe@acmepest.example", "contact_name": "John Doe"}


@pytest.fixture
def hp(dispatch, monkeypatch):
    dispatch.HEALTH.__init__("om_dispatch")
    monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
    monkeypatch.setattr(dispatch, "_llm_opening", lambda *a, **k: "Hello.")
    monkeypatch.setattr(dispatch, "find_vendor_for_incident", lambda conn, inc: VENDOR)
    monkeypatch.setattr(dispatch, "get_site_details", lambda conn, inc: (None, None))
    monkeypatch.setattr(dispatch, "_open_visit_tickets", lambda *a, **k: [])
    monkeypatch.setattr(dispatch, "_review_visit", lambda *a, **k: None)
    return dispatch


class TestDispatchDraftsAndExitCode:
    CONFIG = {"mode": "test"}

    def test_every_draft_failing_exits_2_and_rolls_back(self, hp):
        conn = LogConn(incidents=[_inc(1, site_id=5), _inc(2, site_id=6, ae_site_name="Fairhaven")])
        prov = Provider(fail=True)
        n = hp.dispatch_high_priority(prov, conn, self.CONFIG)
        assert n == 0
        assert conn.rollbacks == 2, "one rollback per failed visit, so later groups start clean"
        assert hp.HEALTH.failed == 2
        assert hp._exit_code(True) == 2

    def test_a_healthy_run_exits_0(self, hp):
        conn = LogConn(incidents=[_inc(1)])
        prov = Provider()
        assert hp.dispatch_high_priority(prov, conn, self.CONFIG) == 1
        assert len(prov.drafts) == 1
        assert hp._exit_code(True) == 0
        assert any(w[0].startswith("UPDATE incident_tracker") and "'DISPATCHED'" in w[0]
                   for w in conn.writes)

    def test_rerun_with_a_pending_row_creates_no_second_draft(self, hp):
        conn = LogConn(incidents=[_inc(1)], fail_final_update=True)
        prov = Provider(can_find=False)
        hp.dispatch_high_priority(prov, conn, self.CONFIG)      # dies after the draft
        assert len(prov.drafts) == 1 and conn.by_status("draft_pending")
        conn.fail_final_update = False
        hp.HEALTH.__init__("om_dispatch")
        hp.dispatch_high_priority(prov, conn, self.CONFIG)      # next run
        assert len(prov.drafts) == 1, "no second vendor email for the same ticket"
        assert hp._exit_code(True) == 2
        assert any("check the mailbox Drafts" in r for r in hp.HEALTH.side_effect_failures)

    def test_group_members_share_one_draft_and_each_is_logged(self, hp):
        conn = LogConn(incidents=[_inc(1), _inc(2), _inc(3)])
        prov = Provider()
        assert hp.dispatch_high_priority(prov, conn, self.CONFIG) == 1
        assert len(prov.drafts) == 1
        assert sorted(r["incident_id"] for r in conn.log) == [1, 2, 3]


# ── item 6: an unsent draft is not "no response" ────────────────────────────

def _thread(msgs):
    return {"messages": msgs}


DRAFT_ONLY = _thread([{"id": "d1", "labelIds": ["DRAFT"], "payload": {"headers": []}}])


def _sent_msg(frm, when_ms, mid="s1"):
    return {"id": mid, "labelIds": ["SENT"], "internalDate": str(when_ms),
            "payload": {"headers": [{"name": "From", "value": frm}]}}


def _days_ago_ms(n):
    return int((time.time() - n * 86400) * 1000)


class TestUnsentDraft:
    def _esc_conn(self, inc):
        conn = LogConn(incidents=[inc], vendors={3: VENDOR})
        return conn

    def _inc(self, **kw):
        return _inc(153, status="DISPATCHED", escalation_draft_created=-1,
                    gmail_thread_id="thr1", gmail_message_id="m1",
                    dispatch_email_sent_at=(datetime.now() - timedelta(days=14)).isoformat(),
                    **kw)

    def test_live_thread_state_names_the_unsent_draft(self, dispatch):
        conn = LogConn()
        _tid, _t, state = dispatch._live_thread_state(
            Provider(thread=DRAFT_ONLY), conn, self._inc())
        assert state == "unsent"

    def test_live_thread_state_for_a_sent_conversation(self, dispatch):
        ours = _sent_msg("ops@example-tenant.com", _days_ago_ms(10))
        _tid, _t, state = dispatch._live_thread_state(
            Provider(thread=_thread([ours])), LogConn(), self._inc())
        assert state == "live"

    def test_lookup_failure_is_unknown_not_unsent(self, dispatch):
        _tid, _t, state = dispatch._live_thread_state(
            Provider(thread_error=RuntimeError("503 backend")), LogConn(), self._inc())
        assert state == "unknown"

    def test_no_followup_is_drafted_for_a_draft_nobody_sent(self, dispatch):
        """The Pine Hollow drafts: 14 days old, never sent, flagged for escalation."""
        dispatch.HEALTH.__init__("om_dispatch")
        conn = self._esc_conn(self._inc())
        prov = Provider(thread=DRAFT_ONLY)
        dispatch.dispatch_escalations(prov, conn, {"mode": "test"})
        assert prov.drafts == []
        assert not any("escalation_draft_created = 1" in w[0] for w in conn.writes)

    def test_followup_is_drafted_when_the_sent_dispatch_has_had_no_reply(self, dispatch,
                                                                          monkeypatch):
        dispatch.HEALTH.__init__("om_dispatch")
        monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
        ours = _sent_msg(dispatch.FROM_EMAIL, _days_ago_ms(10))
        conn = self._esc_conn(self._inc())
        prov = Provider(thread=_thread([ours]))
        dispatch.dispatch_escalations(prov, conn, {"mode": "test"})
        assert len(prov.drafts) == 1

    def test_clock_starts_when_the_draft_is_sent_not_when_it_was_created(
            self, dispatch, monkeypatch):
        """Draft created 14 days ago, sent yesterday: not yet 3 days of silence."""
        dispatch.HEALTH.__init__("om_dispatch")
        monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
        ours = _sent_msg(dispatch.FROM_EMAIL, _days_ago_ms(1))
        conn = self._esc_conn(self._inc())
        prov = Provider(thread=_thread([ours]))
        dispatch.dispatch_escalations(prov, conn, {"mode": "test"})
        assert prov.drafts == []

    def test_reply_relayed_through_our_google_group_suppresses_the_followup(
            self, dispatch, monkeypatch):
        dispatch.HEALTH.__init__("om_dispatch")
        monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
        domain = dispatch.FROM_EMAIL.split("@")[-1]
        ours = _sent_msg(dispatch.FROM_EMAIL, _days_ago_ms(10))
        relay = _sent_msg(f"\"'Acme Pest' via Operations\" <operations@{domain}>",
                          _days_ago_ms(8), mid="s2")
        conn = self._esc_conn(self._inc())
        prov = Provider(thread=_thread([ours, relay]))
        dispatch.dispatch_escalations(prov, conn, {"mode": "test"})
        assert prov.drafts == []
        assert any("Escalation suppressed" in w[0] for w in conn.writes)

    def test_status_email_leads_with_the_unsent_section(self, dispatch, monkeypatch):
        monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
        inc = self._inc()
        inc.update(vendor="Acme Pest", detected_at="2026-08-01T00:00:00")
        unsent = [{"tickets": [inc], "days": 14, "site": "Pine Hollow", "vendor": "Acme Pest"}]
        subject, body = dispatch.compose_dispatch_status_email(
            [inc], [], [], [], {}, unsent=unsent)
        assert "1 UNSENT DRAFT(S)" in subject
        assert body.startswith("!! UNSENT DRAFT")
        assert "UNSENT DRAFT 14d | Acme Pest | Pine Hollow | TKT-00153" in body
        assert "DRAFT NOT SENT" in body          # the awaiting-reply row no longer lies

    def test_unsent_visits_groups_a_visit_by_thread_and_skips_live_ones(self, dispatch):
        a, b = self._inc(), _inc(154, status="DISPATCHED", gmail_thread_id="thr1",
                                 dispatch_email_sent_at=self._inc()["dispatch_email_sent_at"])
        live = _inc(155, status="DISPATCHED", gmail_thread_id="thr2")
        a["vendor"] = b["vendor"] = live["vendor"] = "Acme Pest"

        class Gm:
            def get_thread(self, tid):
                return DRAFT_ONLY if tid == "thr1" else _thread(
                    [_sent_msg("ops@example-tenant.com", _days_ago_ms(5))])
        out = dispatch._unsent_visits(Gm(), LogConn(), [a, b, live])
        assert len(out) == 1 and [t["incident_id"] for t in out[0]["tickets"]] == [153, 154]
        assert out[0]["days"] >= 13
        assert dispatch._unsent_visits(None, LogConn(), [a]) == []

    def test_unassigned_vendor_reports_lead_the_email(self, dispatch, monkeypatch):
        monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
        t = _inc(901, site_id=None, origin="vendor_email", ae_site_name="Cedar Falls",
                 work_category="Vegetation/Pest Control", fault_details="Wasp nest at gate")
        subject, body = dispatch.compose_dispatch_status_email(
            [], [], [], [], {}, unassigned=[t])
        assert "1 UNASSIGNED" in subject and body.startswith("!! UNASSIGNED")
        assert "TKT-00901" in body and "Wasp nest at gate" in body


# ── item 8: one resolver, never rewrite the ticket's site name ──────────────

class ResolverConn(LogConn):
    def __init__(self, inverter_rows, site_rows):
        super().__init__()
        self.inverter_rows, self.site_rows = inverter_rows, site_rows

    def execute(self, sql, params=()):
        low = " ".join(sql.split()).lower()
        if "from inverter_registry" in low:
            return Cur(self.inverter_rows)
        if "from site_registry" in low:
            return Cur(self.site_rows)
        if "select distinct ae_site_name" in low and "incident_tracker" in low:
            return Cur([])
        return super().execute(sql, params)


SITES = [{"site_id": 5, "project_co": "Cedar Falls One LLC", "short_name": "Cedar Falls One"},
         {"site_id": 6, "project_co": "Cedar Falls Two LLC", "short_name": "Cedar Falls Two"}]


class TestSiteResolution:
    def _no_map(self, dispatch, monkeypatch, tmp_path):
        monkeypatch.setattr(dispatch, "module_config_path",
                            lambda m, n: tmp_path / "does-not-exist.json")
        monkeypatch.setattr(dispatch, "_LLM_OK", False)

    def test_ambiguous_name_is_left_unresolved_and_untouched(self, dispatch, monkeypatch,
                                                              tmp_path):
        """'Cedar Falls' names two sites. The old 0.55 difflib tier picked one and
        overwrote ae_site_name with it."""
        self._no_map(dispatch, monkeypatch, tmp_path)
        conn = ResolverConn([], SITES)
        inc = {"incident_id": 7, "ae_site_name": "Cedar Falls"}
        assert dispatch._resolve_incident_site_id(conn, inc) is None
        assert not any(w[0].startswith("UPDATE incident_tracker") for w in conn.writes)

    def test_unique_match_backfills_site_id_only(self, dispatch, monkeypatch, tmp_path):
        self._no_map(dispatch, monkeypatch, tmp_path)
        conn = ResolverConn([], SITES)
        inc = {"incident_id": 7, "ae_site_name": "Cedar Falls Two - Inverter Pad"}
        assert dispatch._resolve_incident_site_id(conn, inc) == 6
        ups = [w for w in conn.writes if w[0].startswith("UPDATE incident_tracker")]
        assert len(ups) == 1
        assert "ae_site_name" not in ups[0][0], "the monitoring name is never rewritten"
        assert ups[0][1] == (6, 7)

    def test_missing_ae_site_map_is_not_an_error_and_uses_the_config_resolver(
            self, dispatch, monkeypatch, tmp_path, capsys):
        self._no_map(dispatch, monkeypatch, tmp_path)
        conn = ResolverConn([], SITES)
        dispatch._resolve_incident_site_id(conn, {"incident_id": 7, "ae_site_name": "Nowhere"})
        assert "lookup failed" not in capsys.readouterr().out
        src = SCRIPT.read_text()
        assert 'module_config_path("om-manager", "ae-site-map.json")' in src
        assert 'os.path.join(OM_ROOT, "ae-site-map.json")' not in src

    def test_ae_site_map_is_read_through_the_resolver_when_present(
            self, dispatch, monkeypatch, tmp_path):
        mp = tmp_path / "ae-site-map.json"
        mp.write_text('{"site_to_llc": {"Meter Only Site": "Cedar Falls One LLC"}}')
        monkeypatch.setattr(dispatch, "module_config_path", lambda m, n: mp)
        monkeypatch.setattr(dispatch, "_LLM_OK", False)

        class C(ResolverConn):
            def execute(self, sql, params=()):
                if "where project_co" in " ".join(sql.split()).lower():
                    return Cur([{"site_id": 5}])
                return super().execute(sql, params)
        conn = C([], [])
        assert dispatch._resolve_incident_site_id(
            conn, {"incident_id": 8, "ae_site_name": "Meter Only Site"}) == 5
