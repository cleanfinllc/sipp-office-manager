"""Second-review fixes: empty polls skip the model review, the cloud path can
find and run the case agent, replay times are UTC, "earlier" means an
intervention, and the dashboard returns its AP connection to the pool."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.run_health import NOOP_MARKER, is_noop_run  # noqa: E402


# ── Empty poll: no model call to say "nothing happened" ──────────────────────

class _History:
    def __init__(self):
        self.saved = []

    def update_review(self, run_id, review):
        self.saved.append((run_id, review))


class _LLM:
    def __init__(self):
        self.calls = 0

    def is_available(self):
        return True

    def review_output(self, text):
        self.calls += 1
        return {"approved": True, "notes": "reviewed"}


def _review(stdout, *, agent="om_case_agent", rc=0):
    from core.supervisor import Supervisor
    llm, history = _LLM(), _History()
    sup = Supervisor(llm, history)
    review = sup.review(run_id=1, agent_key=agent, agent_name="x", stdout=stdout,
                        stderr="", returncode=rc, duration_seconds=1.0)
    return review, llm.calls, history.saved


NOOP_OUT = f"{NOOP_MARKER} nothing to do\nExit codes: 0 = ok"


def test_an_empty_poll_is_recorded_without_a_model_call():
    review, calls, saved = _review(NOOP_OUT)
    assert calls == 0
    assert review["reviewed_by"] == "noop_marker" and review["approved"] is True
    assert saved, "the verdict must still be recorded on the run"


def test_the_marker_is_ignored_for_other_agents_failures_and_logged_errors():
    assert _review(NOOP_OUT, agent="ap_checker")[1] == 1, "only declared agents may skip"
    assert _review(NOOP_OUT, rc=2)[1] == 1, "a degraded run is always reviewed"
    noisy = NOOP_OUT + "\nTraceback (most recent call last):\n  File x\nKeyError: 'boom'"
    assert _review(noisy)[0]["reviewed_by"] != "noop_marker"


def test_is_noop_run_requires_the_line_to_start_with_the_marker():
    assert is_noop_run("om_case_agent", NOOP_OUT, 0)
    assert not is_noop_run("om_case_agent", "said SIPP_NOOP: mid-line", 0)


# ── The cloud path can find the agent and run it as itself ───────────────────

def test_every_shared_job_rider_gets_its_own_agent_module():
    from core.gcp_jobs import SHARED_JOB
    from dashboard.state import _JOB_MODULE_OVERRIDES
    for rider in SHARED_JOB:
        assert _JOB_MODULE_OVERRIDES.get(rider) == rider, (
            f"a dashboard launch of {rider} would run its HOST job's pipeline")


def test_every_agent_in_the_template_config_has_a_wrapper_class():
    """office_manager.py run <key> treats an unregistered key as natural language."""
    from agents import AGENT_CLASSES
    agents = json.loads((ROOT / "config" / "office-config.json")
                        .read_text(encoding="utf-8"))["agents"]
    missing = sorted(k for k, v in agents.items()
                     if v.get("script") and k not in AGENT_CLASSES)
    assert not missing, f"agents with no wrapper class: {missing}"


def test_the_case_agent_wrapper_passes_the_dashboard_flags_and_nothing_for_a_poll():
    from agents import AGENT_CLASSES
    cfg = json.loads((ROOT / "config" / "office-config.json")
                     .read_text(encoding="utf-8"))["agents"]["om_case_agent"]
    agent = AGENT_CLASSES["om_case_agent"](cfg)
    assert agent.resolved_args({}) == []
    key = "manual:ops@example.com:2026-11-12T09:00:00"
    assert agent.resolved_args({"--incident": "42", "--trigger": "manual",
                                "--trigger-key": key}) == [
        "--incident", "42", "--trigger", "manual", "--trigger-key", key]


# ── Replay times compare in UTC ───────────────────────────────────────────────

def test_mail_dates_are_converted_to_utc_not_stripped():
    from core.om_case.case_file import _iso, _parse_dt
    assert _parse_dt("Tue, 06 Oct 2026 20:00:00 -0700").isoformat() == "2026-10-07T03:00:00"
    assert _iso("2026-10-03 09:00:00.123+02:00") == "2026-10-03T07:00:00"
    assert _iso("2026-10-03T09:00:00") == "2026-10-03T09:00:00"     # naive = UTC
    assert _parse_dt("not a date") is None


def test_a_reply_after_the_decision_point_in_utc_is_hidden():
    from types import SimpleNamespace

    from core.om_case.case_file import CaseFile, _thread

    class Mail:
        def get_thread(self, tid):
            return {"messages": [{"id": "late"}]}

        def get_message(self, mid, include_body=False):
            # 20:00 -0700 = 03:00 UTC the next day: AFTER an as_of of 01:00 UTC.
            return SimpleNamespace(date="Tue, 06 Oct 2026 20:00:00 -0700",
                                   from_="v", subject="s", body="b")

    case = CaseFile(incident_id=1, as_of="2026-10-07T01:00:00",
                    ticket={"gmail_thread_id": "t"})
    _thread(case, Mail())
    assert case.thread == [], "a reply from the future was shown to the replay"


# ── "Acted earlier" means an intervention, not a note ────────────────────────

def test_a_note_on_an_idle_day_is_not_acting_earlier():
    from core.om_agent.eval import DecisionPoint, replay
    idle = [DecisionPoint(1, "2026-09-02T09:00:00", "")]
    assert replay(idle, lambda p: (["add_note"], 0)).earlier == []
    assert replay(idle, lambda p: (["add_note"], 0)).agree == 1
    hit = replay(idle, lambda p: (["add_note", "escalate_to_human"], 0)).earlier
    assert hit and hit[0]["agent"] == "escalate_to_human"


# ── The dashboard returns its AP connection to the pool ──────────────────────

def test_the_ap_connection_is_closed_even_when_the_block_raises(monkeypatch):
    import dashboard.blueprints.om as om_bp

    closed = []

    class Conn:
        def close(self):
            closed.append(1)

    monkeypatch.setattr(om_bp, "get_connection", lambda name: Conn())
    for _ in range(7):                       # the pool held five
        with om_bp._ap_connection() as ap:
            assert ap is not None
    try:
        with om_bp._ap_connection():
            raise RuntimeError("case build failed")
    except RuntimeError:
        pass
    assert len(closed) == 8


def test_an_unreachable_ap_yields_none_and_closes_nothing(monkeypatch):
    import dashboard.blueprints.om as om_bp

    def boom(name):
        raise RuntimeError("pool exhausted")

    monkeypatch.setattr(om_bp, "get_connection", boom)
    with om_bp._ap_connection() as ap:
        assert ap is None


# ── Third review ─────────────────────────────────────────────────────────────

def test_a_note_proposed_ahead_of_the_right_draft_still_agrees():
    """The idle-day rule looked past notes; the reality-day rule scored the first
    action only, so the two halves of the report disagreed about 'the proposal'."""
    from core.om_agent.eval import DecisionPoint, replay
    point = [DecisionPoint(1, "2026-09-02T09:00:00", "draft_vendor_followup")]
    hit = replay(point, lambda p: (["add_note", "draft_vendor_followup"], 0))
    assert hit.agree == 1 and hit.disagree == []
    miss = replay(point, lambda p: (["add_note", "escalate_to_human"], 0))
    assert miss.agree == 0 and miss.disagree[0]["agent"] == "escalate_to_human"
    quiet = replay(point, lambda p: (["add_note"], 0))
    assert quiet.agree == 0 and quiet.disagree[0]["agent"] == "add_note"


def test_a_disabled_agent_is_not_handled():
    from core.om_agent.graph import run_case
    from core.om_case.case_file import CaseFile
    case = CaseFile(incident_id=1)
    case.ticket = {"incident_id": 1, "status": "DISPATCHED"}
    out = run_case(case=case, conn=None, config={"enabled": False}, dry_run=True)
    assert out.status == "skipped" and out.handled is False
