"""Defects found by the first LIVE production run of the case agent (2026-11-12).

1. The SLA engine queried columns ``sla_targets`` never had, so every case logged
   a CRITICAL traceback (the supervisor graded the run failure/HIGH) and the
   agent never saw an SLA; /api/om/sla-clocks returned [] on every request.
2. A ticket whose thread id is a stale DRAFT id got Gmail 400 "Invalid id value",
   so the case was "thread unreachable" and the run degraded.
Plus: a disabled agent still polled and built case files every 15 minutes.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.monitoring import sla_engine  # noqa: E402
from core.om_case.case_file import build_case_file  # noqa: E402
from tests.unit.test_case_file import FakeAp, FakeOm, _conns  # noqa: E402


# ── 1. SLA ────────────────────────────────────────────────────────────────────

def test_the_case_reads_the_vendors_sla_from_the_real_columns():
    om = FakeOm()
    om.ticket["priority"] = "HIGH_PRIORITY"
    case = build_case_file(42, conns=_conns(om=om), mail=None)
    targets = case.vendor["sla_targets"]
    assert {t["sla_id"] for t in targets} == {1, 2}, "vendor 7's target + the default"
    assert not any("SLA" in f and "unavailable" in f for f in case.facts), case.facts
    assert case.vendor["sla_priority"] == "HIGH_PRIORITY"


def test_an_sla_read_failure_is_a_fact_not_a_traceback():
    class Broken(FakeOm):
        def execute(self, sql, params=()):
            if "FROM sla_targets" in sql:
                raise RuntimeError("column does not exist")
            return super().execute(sql, params)

        def rollback(self):
            pass

    case = build_case_file(42, conns=_conns(om=Broken()), mail=None)
    assert any("SLA targets unavailable" in f for f in case.facts)


def test_sla_priority_and_target_choice():
    assert sla_engine.sla_priority("high_priority") == "HIGH_PRIORITY"
    assert sla_engine.sla_priority("BATCH") == "normal"
    targets = [{"vendor_id": None, "priority": "normal", "sla_id": 1},
               {"vendor_id": 7, "priority": "normal", "sla_id": 2},
               {"vendor_id": None, "priority": "HIGH_PRIORITY", "sla_id": 3}]
    assert sla_engine.pick_target(targets, 7, "normal")["sla_id"] == 2
    assert sla_engine.pick_target(targets, 9, "normal")["sla_id"] == 1
    assert sla_engine.pick_target(targets, 7, "HIGH_PRIORITY")["sla_id"] == 3
    assert sla_engine.pick_target(targets, None, "normal")["sla_id"] == 1


class _ClockConn:
    """incident_tracker + sla_targets, with an AWARE detected_at (what psycopg2
    returns for TIMESTAMPTZ) — subtracting it from naive utcnow() used to raise."""

    def __init__(self, detected):
        self.detected = detected

    def execute(self, sql, params=()):
        norm = " ".join(sql.split())
        if "FROM incident_tracker" in norm:
            rows = [{"incident_id": 5, "ae_site_name": "S", "ae_inverter_name": "I",
                     "priority": "HIGH_PRIORITY", "status": "DISPATCHED",
                     "vendor_id": 7, "detected_at": self.detected, "created_at": None}]
        elif "FROM sla_targets" in norm:
            rows = [{"sla_id": 1, "vendor_id": 7, "contract_ref": None,
                     "priority": "HIGH_PRIORITY", "response_hours": 4.0,
                     "arrival_hours": 24.0, "resolution_hours": 72.0}]
        else:
            raise AssertionError(norm)
        return SimpleNamespace(fetchall=lambda: rows)


def test_sla_clocks_compute_from_real_columns_with_aware_times():
    detected = datetime.now(timezone.utc) - timedelta(hours=15)
    clocks = sla_engine.compute_sla_clocks(conn=_ClockConn(detected))
    assert len(clocks) == 1, "the endpoint answered [] on every request"
    c = clocks[0]
    assert c["response_status"] == "BREACHED"          # 15h > 4h
    assert c["onsite_status"] == "WARNING"              # 9h of 24h left (< 50%)
    assert c["resolution_status"] == "OK"
    assert c["breach"] is True and c["sla_id"] == 1


# ── 2. A stale draft thread id ────────────────────────────────────────────────

class DraftOm(FakeOm):
    def __init__(self):
        super().__init__()
        self.ticket["gmail_thread_id"] = "r4200000000000000003"   # a DRAFT id


class Mail:
    """get_thread on a draft id is what Gmail answers with 400 — it must not be called."""

    def __init__(self, sent_thread=None):
        self.sent_thread = sent_thread
        self.thread_calls = []

    def get_thread(self, thread_id):
        self.thread_calls.append(thread_id)
        if thread_id.startswith("r"):
            raise RuntimeError('<HttpError 400 ... "Invalid id value">')
        return {"messages": [{"id": "m-real"}]}

    def fetch_messages(self, query="", max_results=5, folder_scope="default", hydrate=True):
        found = [SimpleNamespace(thread_id=self.sent_thread)] if self.sent_thread else []
        return SimpleNamespace(messages=found)

    def get_message(self, mid, include_body=False):
        return SimpleNamespace(date="2026-10-06", from_="v@example.com",
                               subject="re", body="on our way")


def test_a_draft_id_is_recovered_to_the_sent_thread_and_read():
    mail = Mail(sent_thread="18f3a2b4c5d6e7f8")
    case = build_case_file(42, conns=_conns(om=DraftOm(), ap=FakeAp()), mail=mail)
    assert mail.thread_calls == ["18f3a2b4c5d6e7f8"], "the draft id reached Gmail"
    assert case.thread_status == "ok" and case.thread
    assert any("draft id" in f for f in case.facts)


def test_a_draft_never_sent_is_not_an_unreachable_thread():
    mail = Mail(sent_thread=None)
    case = build_case_file(42, conns=_conns(om=DraftOm(), ap=FakeAp()), mail=mail)
    assert mail.thread_calls == []
    assert case.thread_status == "draft_unsent", case.thread_status
    assert any("not been sent" in f for f in case.facts)


def test_a_failed_recovery_search_is_unreachable_not_unsent():
    class Down(Mail):
        def fetch_messages(self, **kw):
            raise RuntimeError("mailbox unreachable")

    case = build_case_file(42, conns=_conns(om=DraftOm(), ap=FakeAp()), mail=Down())
    assert case.thread_status == "unreachable", "an outage was reported as 'never sent'"
    assert "recovery failed" in case.thread_error


def test_recovery_writes_nothing():
    """The case file is read-only: persisting a recovered id is the monitor's job."""
    class Recording(DraftOm):
        def __init__(self):
            super().__init__()
            self.sql = []

        def execute(self, sql, params=()):
            self.sql.append(" ".join(sql.split()))
            return super().execute(sql, params)

    om = Recording()
    build_case_file(42, conns=_conns(om=om, ap=FakeAp()), mail=Mail("18f3a2b4c5d6e7f8"))
    assert not any(s.split()[0].upper() in ("UPDATE", "INSERT", "DELETE") for s in om.sql)


# ── 3. A disabled agent does nothing ──────────────────────────────────────────

def test_a_disabled_agent_poll_reads_nothing(monkeypatch, capsys):
    from core.run_health import NOOP_MARKER
    from core.script_loader import load_script
    import core.config_loader as config_loader

    agent = load_script(ROOT / "modules" / "om-manager" / "scripts" / "8-case-agent.py")
    real = config_loader.get_config
    monkeypatch.setattr(config_loader, "get_config",
                        lambda name, *a, **k: {"enabled": False} if name == "om-agent"
                        else real(name, *a, **k))
    monkeypatch.setattr(agent, "connections",
                        lambda: (_ for _ in ()).throw(AssertionError("opened the DB")))
    monkeypatch.setattr(sys, "argv", ["8-case-agent.py"])
    assert agent.main() == 0
    assert any(l.startswith(NOOP_MARKER) for l in capsys.readouterr().out.splitlines())


def test_eval_reports_how_many_actions_were_proposed_per_point():
    from core.om_agent.eval import DecisionPoint, format_report, replay
    r = replay([DecisionPoint(1, "2026-09-02T09:00:00", "draft_vendor_followup")],
               lambda p: (["add_note", "escalate_to_human", "draft_vendor_followup"], 0))
    assert r.as_dict()["actions_per_point"] == 3.0
    assert "actions proposed per point: 3.0" in format_report(r)


# ── 4. The case states TODAY (found by the second live run) ───────────────────

class PmOm(FakeOm):
    """Ticket 409's shape: a PM ticket whose work order was due 2026-11-10."""

    def __init__(self, rows):
        super().__init__()
        self.ticket["origin"] = "pm_scheduled"
        self.pm_rows = rows

    def execute(self, sql, params=()):
        if "FROM pm_work_orders" in " ".join(sql.split()):
            from tests.unit.test_case_file import _Cursor
            return _Cursor(self.pm_rows)
        return super().execute(sql, params)


def _pm(due, completed=None, wo=1):
    return {"pm_wo_id": wo, "pm_id": 1, "site_id": 1, "due_date": due,
            "status": "scheduled", "completed_at": completed}


def test_a_live_case_states_today_and_counts_the_overdue_days():
    """Production 2026-11-12: with no date in the case the model reasoned that a
    PM due 2026-11-10 'has not passed'."""
    from core.om_case.case_file import render
    case = build_case_file(42, conns=_conns(om=PmOm([_pm("2026-11-10")])), mail=None,
                           now="2026-11-12T17:49:00")
    text = render(case)
    assert "TODAY: 2026-11-12 (Thursday)" in text
    assert "OVERDUE by 2 day(s)" in text


def test_due_today_future_and_completed_work_orders():
    from core.om_case.case_file import render
    om = PmOm([_pm("2026-11-12", wo=1), _pm("2026-11-20", wo=2),
               _pm("2026-11-01", completed="2026-11-02", wo=3)])
    text = render(build_case_file(42, conns=_conns(om=om), mail=None,
                                  now="2026-11-12T09:00:00"))
    assert "due TODAY" in text and "due in 8 day(s)" in text
    assert text.count("OVERDUE") == 0, "a completed work order is not overdue"


def test_a_replay_states_its_as_of_moment_not_today():
    from core.om_case.case_file import render
    text = render(build_case_file(42, conns=_conns(), mail=None,
                                  as_of="2026-10-05T08:00:00",
                                  now="2026-11-12T00:00:00"))
    assert "AS OF: 2026-10-05 (Monday)" in text and "TODAY:" not in text
    assert "days since detected=4" in text, "ages are measured at as_of, not today"


def test_without_an_injected_now_the_case_uses_the_current_utc_date():
    from core.om_case.case_file import render
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert f"TODAY: {today}" in render(build_case_file(42, conns=_conns(), mail=None))


def test_the_prompt_tells_the_model_to_judge_dates_against_today():
    from core.om_agent.prompt import PROMPT_VERSION, SYSTEM_PROMPT
    assert "TODAY" in SYSTEM_PROMPT and "OVERDUE by N" in SYSTEM_PROMPT
    # The version is the content hash now (config/prompts/om_case_agent.md):
    # a prompt change cannot forget to bump it.
    assert PROMPT_VERSION.startswith("om_case_agent@")
    assert PROMPT_VERSION.endswith(SYSTEM_PROMPT.short_hash)
