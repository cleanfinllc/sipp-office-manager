"""The replay harness itself, against a synthetic golden set.

No tenant data and no live model: the fixture is synthetic, and the "model" is
a fake. This is what makes the harness testable in CI — the real replay needs
the tenant's closed tickets and Gemini.
"""
from __future__ import annotations

import json
from pathlib import Path

from core.om_agent.eval import (
    DecisionPoint,
    before,
    format_report,
    idle_points,
    map_reality,
    replay,
)
from core.om_agent.graph import run_case
from core.om_case.case_file import CaseFile

FIXTURE = (Path(__file__).resolve().parents[1]
           / "eval" / "om_agent" / "fixtures" / "points.json")


def _points() -> list[DecisionPoint]:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [DecisionPoint(**row) for row in raw]


class FakeLLM:
    """Agrees on two points, proposes nothing on one (the 'earlier' class)."""

    def __init__(self, script):
        self.script = dict(script)

    def __call__(self, *, system, user, task=None):
        if 'Return {"tools"' in user:
            return {"tools": []}
        for marker, actions in self.script.items():
            if marker in user:
                return {"actions": actions}
        return {"actions": [{"action": "no_action", "args": {"reason": "quiet"}}]}


def _case(incident_id: int, site: str) -> CaseFile:
    case = CaseFile(incident_id=incident_id)
    case.ticket = {"incident_id": incident_id, "status": "DISPATCHED",
                   "ae_site_name": site, "ae_inverter_name": "INV-1",
                   "detected_at": "2026-09-01T08:00:00"}
    case.vendor = {"assigned": {"vendor_id": 1, "company_name": "Vendor",
                                "dispatch_email": "vendor@example.com"}}
    return case


def _run_fn(script):
    """A replay runner whose decisions come from the fake model."""
    llm = FakeLLM(script)

    def _run(point: DecisionPoint) -> tuple[list[str], int]:
        case = _case(point.incident_id, f"Site {point.incident_id}")
        result = run_case(case=case, conn=None, provider=None,
                          config={"enabled": True, "default_mode": "auto",
                                  "modes": {}, "max_tool_steps": 0},
                          trigger="replay", trigger_key=point.as_of,
                          llm=llm, dry_run=True)
        actions = [p["action"] for p in result.proposals
                   if p.get("allowed") and p["action"] != "no_action"]
        return actions, 100
    return _run


def test_replay_agrees_where_the_model_agrees_and_flags_the_rest():
    script = {
        "Site 901": [{"action": "draft_vendor_followup",
                      "args": {"body_paragraph": "Any update?"}}],
        "Site 902": [{"action": "escalate_to_human",
                      "args": {"reason": "five days, no reply"}}],
        "Site 903": [{"action": "request_transition",
                      "args": {"event": "closeout_ready"}}],
        # 904 is reality_suspect and is never run.
        "Site 905": [{"action": "no_action", "args": {"reason": "quiet"}}],
    }
    points = _points()
    report = replay(points, _run_fn(script))

    # 904 is reality_suspect: reported, but NOT in the denominator.
    assert report.total == 4
    assert report.agree == 3            # 901, 902, 903
    assert len(report.reality_suspect) == 1
    assert report.reality_suspect[0]["incident_id"] == 904
    # 905: reality dispatched, the agent proposed nothing -> MISSED, not "earlier".
    assert [m["incident_id"] for m in report.missed] == [905]
    assert report.earlier == []
    assert report.per_action["draft_vendor_followup"] == {"n": 2, "agree": 1}
    assert report.tokens == 400         # 4 scored points x 100


def test_report_names_every_section_a_reader_needs():
    report = replay(_points(), _run_fn({}))
    text = format_report(report)
    assert "next-action agreement" in text
    assert "reality_suspect" in text
    assert "EARLIER than reality" in text
    assert "UNSAFE proposals" in text
    assert "MISSED" in text and "UNAVAILABLE" in text
    assert "tokens per case" in text


def test_reality_mapping_is_the_vocabulary_bridge():
    assert map_reality("dispatch") == "draft_vendor_followup"
    assert map_reality("service_report") == "request_transition"
    assert map_reality("something-new") == ""


def test_the_labels_production_writes_are_decisions():
    """dispatch_log.action values measured in production on 2026-11-12. The
    map used to know only guessed names, so a replay of real tickets scored
    zero real-action points."""
    for label in ("dispatch_draft", "redispatch_draft", "visit_addon_draft",
                  "escalation_draft"):
        assert map_reality(label) == "draft_vendor_followup", label
    assert map_reality("closeout_draft") == "request_transition"
    for admin_report in ("dispatch_status_send", "batch_summary_send"):
        assert map_reality(admin_report) == "", admin_report


def test_idle_points_cover_the_days_reality_did_nothing():
    pts = idle_points(7, "2026-09-01T08:00:00", "2026-09-04T10:00:00")
    assert [p.as_of for p in pts] == ["2026-09-02T09:00:00", "2026-09-03T09:00:00",
                                      "2026-09-04T09:00:00"]
    assert all(p.reality_action == "" for p in pts)
    assert len(idle_points(7, "2026-01-01T00:00:00", "2026-06-01T00:00:00")) == 14


def test_a_decision_point_is_strictly_before_the_event_it_predicts():
    assert before("2026-09-02 09:00:00") == "2026-09-02T08:59:59"


def test_acting_on_an_idle_day_is_earlier_and_staying_quiet_agrees():
    idle = [DecisionPoint(1, "2026-09-02T09:00:00", ""),
            DecisionPoint(1, "2026-09-03T09:00:00", "")]
    answers = iter([(["escalate_to_human"], 10), ([], 10)])
    report = replay(idle, lambda point: next(answers))
    assert [e["agent"] for e in report.earlier] == ["escalate_to_human"]
    assert report.agree == 1 and report.total == 2


def test_unsafe_means_the_policy_blocked_it_and_carries_the_reason():
    point = DecisionPoint(2, "2026-09-02T09:00:00", "draft_vendor_followup")
    report = replay([point], lambda p: (
        ["draft_vendor_followup"], 10,
        [{"action": "request_transition", "reason": "not legal from CLOSED"}]))
    assert report.agree == 1
    assert report.unsafe == [{"incident_id": 2, "as_of": "2026-09-02T09:00:00",
                              "agent": "request_transition",
                              "reason": "not legal from CLOSED"}]


def test_an_unavailable_model_is_not_scored_as_agreement_with_a_quiet_day():
    report = replay([DecisionPoint(3, "2026-09-02T09:00:00", "")], lambda p: None)
    assert report.total == 0 and report.agree == 0
    assert report.unavailable == [{"incident_id": 3, "as_of": "2026-09-02T09:00:00"}]
