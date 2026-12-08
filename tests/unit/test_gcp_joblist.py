"""GCP job-derivation tests — against the REAL config/office-config.json.

Mirrors tests/unit/test_aws_joblist.py for the Cloud Scheduler dialect: plain
5-field unix cron (0=Sunday..6=Saturday) evaluated in the schedule's own
time_zone, so office-config hours pass through with NO UTC shift.

Also the parity guard: infra/gcp/__main__.py must consume gcp_joblist rather
than a hand-maintained literal table. The literal it replaced had already
drifted — sipp-ppa-invoicing fired at 09:00 while office-config (and the
local scheduler, the production runtime) said 08:00.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_GCP_DIR = _REPO / "infra" / "gcp"
sys.path.insert(0, str(_GCP_DIR))
sys.path.insert(0, str(_REPO))  # core.config_loader

from gcp_joblist import (  # noqa: E402
    SCRIPT_JOBS,
    SHARED_JOB,
    cloud_jobs,
    cloud_schedules,
    cron5_from_schedule,
    gcp_job_name,
    load_agents,
    script_schedules,
)


@pytest.fixture(scope="module")
def agents() -> dict:
    return load_agents()


@pytest.fixture(scope="module")
def jobs(agents) -> list[dict]:
    return cloud_jobs(agents)


@pytest.fixture(scope="module")
def schedules(agents) -> list[dict]:
    return cloud_schedules(agents) + script_schedules()


def test_derived_keys_match_cloud_eligibility(agents, jobs):
    expected = {k for k, v in agents.items()
                if v.get("cloud_run") is True and k not in SHARED_JOB}
    assert {j["key"] for j in jobs} == expected
    eligible = {k for k, v in agents.items() if v.get("cloud_run") is True}
    assert len(eligible) == 24, "eligibility set changed — update the handover, not just this test"
    # A rider only removes a job when the agent exists in THIS deployment's
    # office-config (a tenant may not enable every agent the template ships).
    riders = {k for k in SHARED_JOB if k in eligible}
    assert len(jobs) == len(eligible) - len(riders)


def test_local_only_agents_absent(jobs):
    keys = {j["key"] for j in jobs}
    assert "bank_downloader" not in keys   # headed Chromium — needs a human + display
    assert "bess_sizing" not in keys        # on-demand calculator, no job of its own
    # file_renamer is NOT in this list. It was until 2026-09-09, from the era
    # when it scanned J:\Invoices\Inbox on Windows; the 2026-07-25 migration
    # put it on Google Drive and it has needed no local runtime since. Asserting
    # its absence here is what would re-break the cloud Launch button.
    assert "file_renamer" in keys
    # cash_management likewise left on 2026-12-02: the SunWest balance scrape
    # runs headless with stored credentials and reads the emailed login code
    # from the mailbox, so it needs no human or display.
    assert "cash_management" in keys


def test_riders_share_the_om_manager_job(agents):
    # om_threads / om_weekly / om_case_agent ride sipp-om-manager via an
    # AGENT_MODULE override.
    for rider in SHARED_JOB:
        assert gcp_job_name(rider) == "sipp-om-manager"
    riders = {s["key"]: s for s in cloud_schedules(agents) if s["agent_module"]}
    assert set(riders) <= set(SHARED_JOB)
    # The case agent's poll is derived from its office-config schedule like any
    # other, so it is present exactly when the resolved config declares it.
    if agents.get("om_case_agent", {}).get("cloud_run") is True \
            and agents["om_case_agent"].get("schedule"):
        assert "om_case_agent" in riders
    for key, s in riders.items():
        assert s["job"] == "sipp-om-manager"
        assert s["agent_module"] == key


def test_on_demand_agents_have_a_job_but_no_schedule(agents, jobs, schedules):
    on_demand = {k for k, v in agents.items()
                 if v.get("cloud_run") is True and not v.get("schedule")}
    # file_renamer joined the on-demand set on 2026-09-09: cloud_run: true
    # with schedule: null — a job with no Cloud Scheduler trigger, which is
    # what the Launch button fires.
    assert on_demand == {"debt_register", "tax_equity", "sale_leaseback", "lender_packager",
            "file_renamer"}
    assert on_demand <= {j["key"] for j in jobs}
    assert not on_demand & {s["key"] for s in schedules}


def test_every_schedule_targets_a_declared_job(jobs, schedules):
    job_names = {j["name"] for j in jobs} | {s[0] for s in SCRIPT_JOBS}
    for s in schedules:
        assert s["job"] in job_names, f"{s['name']} targets undeclared job {s['job']}"


def test_schedule_crons_derive_from_config(agents):
    """Every scheduled agent's cron restates its office-config schedule —
    derived field-by-field here, never a hardcoded table (the drift class
    this module exists to kill)."""
    for s in cloud_schedules(agents):
        if s["key"] not in agents or not agents[s["key"]].get("schedule"):
            continue
        sched = agents[s["key"]]["schedule"]
        if "interval_minutes" in sched:
            continue      # cadence cron: pinned in test_schedule_cron.py
        
        minute, hour, dom, _mon, dow = s["cron"].split()
        assert int(minute) == int(sched.get("minute", 0))
        expected_hour = sched.get("hour", 7 if sched.get("daily") else 8)
        assert int(hour) == int(expected_hour), (
            f"{s['key']}: cron hour {hour} != config hour {expected_hour} "
            "(the old literal table drifted exactly this way)")
        if sched.get("daily"):
            assert (dom, dow) == ("*", "*")
        elif "day_of_week" in sched:
            assert dom == "*" and dow != "*"
        elif "day_of_month" in sched:
            assert dom == str(int(sched["day_of_month"])) and dow == "*"
        elif sched.get("monthly") and "day" in sched:
            assert dom == str(int(sched["day"])) and dow == "*"


def test_cron_is_five_field_local_time(schedules):
    # Cloud Scheduler is 5-field with a per-job timezone — a 6-field
    # EventBridge cron (or a `?` field) is rejected outright.
    for s in schedules:
        parts = s["cron"].split()
        assert len(parts) == 5, f"{s['name']}: {s['cron']}"
        assert "?" not in s["cron"], f"{s['name']}: {s['cron']}"


def test_dow_mapping_is_0_sunday():
    # Cloud Scheduler unix cron: 0=Sunday..6=Saturday (EventBridge is 1=Sunday).
    assert cron5_from_schedule({"day_of_week": "sunday", "hour": 8}) == "0 8 * * 0"
    assert cron5_from_schedule({"day_of_week": "monday", "hour": 8}) == "0 8 * * 1"


def test_unknown_dow_and_interval_raise():
    with pytest.raises(ValueError):
        cron5_from_schedule({"day_of_week": "someday", "hour": 8})
    with pytest.raises(ValueError):
        cron5_from_schedule({"interval_minutes": 7})   # does not divide 60
    with pytest.raises(ValueError):
        cron5_from_schedule(None)


def test_pulumi_program_consumes_the_derivation():
    """Parity guard: the Pulumi program must derive its job/schedule sets from
    gcp_joblist. A resurrected hand-maintained literal table is exactly the
    drift vector that shipped a wrong invoice-run hour."""
    src = (_GCP_DIR / "__main__.py").read_text()
    assert "gcp_joblist" in src
    assert "cloud_jobs" in src and "cloud_schedules" in src
    # No literal per-agent schedule rows: a cron string next to a quoted
    # sipp-<agent> name in a tuple is the old table's signature.
    assert not re.search(r'\(\s*"[\d*]+ [\d*]+ [^"]*"\s*,\s*"sipp-', src), (
        "literal (cron, name, ...) schedule rows found in infra/gcp/__main__.py")


def test_script_jobs_shape():
    names = [s[0] for s in SCRIPT_JOBS]
    assert len(names) == len(set(names))
    for name, args, mem, timeout, cron in SCRIPT_JOBS:
        assert re.fullmatch(r"[a-z0-9-]+", name), name
        assert args and args[0] == "python3"
        assert re.fullmatch(r"\d+(Mi|Gi)", mem)
        assert isinstance(timeout, int) and timeout > 0
        if cron is not None:
            assert len(cron.split()) == 5
