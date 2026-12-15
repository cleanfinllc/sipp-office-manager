"""Phase 5 wiring: the agent is in the loop, and the schedule diff is honest.

The pipeline step order matters: the case agent runs AFTER dispatch so it sees
the drafts this pass created. The Cloud Scheduler entry is a DIFF, not an
applied change — this test pins the exact trigger so an accidental deploy-time
edit is visible in review.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.gcp_jobs import SHARED_JOB, gcp_job_name  # noqa: E402
from core.script_loader import load_script  # noqa: E402


def _runner():
    return load_script(ROOT / "modules" / "om-manager" / "scripts" / "run-om-manager.py")


def test_case_agent_runs_after_dispatch():
    scripts = [name for name, _ in _runner().PIPELINE_SCRIPTS]
    assert "8-case-agent.py" in scripts
    assert scripts.index("8-case-agent.py") > scripts.index("3-dispatch.py"), \
        "the case agent must see the drafts dispatch just created"
    assert scripts[-1] == "8-case-agent.py"


def test_step_8_is_keyed_by_script_number():
    by_number = _runner().STEP_BY_NUMBER
    assert by_number[8][0] == "8-case-agent.py"


def test_the_agent_rides_the_om_manager_job():
    assert SHARED_JOB["om_case_agent"] == "om_manager"
    assert gcp_job_name("om_case_agent") == "sipp-om-manager"


def test_the_cloud_poll_is_derived_from_the_agents_own_schedule():
    """07:07-19:52 every 15 minutes, minute 7 so it does not collide with the
    07:00 pipeline on a shared 25-connection database. Derived from the TRACKED
    template's schedule object, so a tenant override cannot hide a regression."""
    import json

    from infra.gcp.gcp_joblist import cloud_schedules

    template = json.loads((ROOT / "config" / "office-config.json")
                          .read_text(encoding="utf-8"))
    agent = template["agents"]["om_case_agent"]
    scheduled = cloud_schedules({"om_case_agent": agent})
    assert len(scheduled) == 1
    entry = scheduled[0]
    assert entry["name"] == "sipp-om-case-poll"
    assert entry["job"] == "sipp-om-manager"
    assert entry["agent_module"] == "om_case_agent"
    assert entry["cron"] == "7,22,37,52 7-19 * * *"


def test_the_agent_is_declared_in_the_tracked_template():
    """The TRACKED office-config template declares it (a tenant override may
    not have picked it up yet — that is the operator's deploy step)."""
    import json

    template = json.loads((ROOT / "config" / "office-config.json").read_text())
    agent = template.get("agents", {}).get("om_case_agent")
    assert agent is not None, "the tracked template has no om_case_agent entry"
    assert agent["script"] == "scripts/8-case-agent.py"
    assert agent["schedule"] == {"interval_minutes": 15, "minute": 7,
                                 "start_hour": 7, "end_hour": 19}
    assert agent["cloud_run"] is True
    assert (ROOT / agent["project_path"] / agent["script"]).exists()
