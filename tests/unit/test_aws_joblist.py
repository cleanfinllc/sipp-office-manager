"""AWS job-derivation tests — against the REAL config/office-config.json.

Mirrors tests/unit/test_azure_joblist.py, but for the EventBridge Scheduler
dialect: 6-field cron (minute hour day-of-month month day-of-week year) with
day-of-week numbered 1=Sunday..7=Saturday and `?` in day-of-week when
day-of-month is set. Verified against
https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_AWS_DIR = _REPO / "infra" / "aws"
sys.path.insert(0, str(_AWS_DIR))
sys.path.insert(0, str(_REPO))  # core.config_loader

from aws_joblist import (  # noqa: E402
    SCRIPT_JOBS,
    cloud_jobs,
    cron_from_schedule,
    load_agents,
)


@pytest.fixture(scope="module")
def agents() -> dict:
    return load_agents()


@pytest.fixture(scope="module")
def jobs(agents) -> list[dict]:
    return cloud_jobs(agents, utc_offset_hours=8)


def test_derived_keys_match_cloud_eligibility(agents, jobs):
    expected = {k for k, v in agents.items() if v.get("cloud_run") is True}
    derived = {j["key"] for j in jobs}
    assert derived == expected
    assert len(expected) == 24, "eligibility set changed — update the handover, not just this test"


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


def test_manual_jobs(jobs):
    manual = {j["key"] for j in jobs if j["trigger"] == "Manual"}
    # file_renamer joined on 2026-09-09 — cloud-eligible, schedule: null.
    assert manual == {"debt_register", "tax_equity", "sale_leaseback", "lender_packager",
            "file_renamer"}


def test_job_names_conform(jobs):
    # EventBridge schedule names: 1-64 chars matching [a-zA-Z0-9_.-]+
    for j in jobs:
        assert re.fullmatch(r"[a-zA-Z0-9_.-]+", j["name"]), j["name"]
        assert 1 <= len(j["name"]) <= 64, j["name"]


def test_cron_is_six_field(jobs):
    """EventBridge is 6-field; a 5-field cron from the Azure/GCP dialect is
    rejected by the scheduler — this is the guard that would have caught the
    dialect difference."""
    for j in jobs:
        if j["cron6"]:
            parts = j["cron6"].split()
            assert len(parts) == 6, f"{j['key']}: {j['cron6']}"
            assert re.fullmatch(r"[0-9*?/,/-]+", parts[5]), j["cron6"]  # year field


def test_dow_mapping_is_1_sunday():
    # EventBridge: 1=Sunday, 7=Saturday (DIFFERENT from Azure's 0=Sunday).
    assert cron_from_schedule({"day_of_week": "sunday", "hour": 8}, utc_offset_hours=0) == "0 8 ? * 1 *"
    assert cron_from_schedule({"day_of_week": "monday", "hour": 8}, utc_offset_hours=0) == "0 8 ? * 2 *"
    assert cron_from_schedule({"day_of_week": "saturday", "hour": 8}, utc_offset_hours=0) == "0 8 ? * 7 *"


def test_dom_uses_question_mark_in_dow():
    # When day-of-month is a value, day-of-week MUST be `?`.
    assert cron_from_schedule({"day_of_month": 5, "hour": 8}, utc_offset_hours=0) == "0 8 5 * ? *"
    assert cron_from_schedule({"monthly": True, "day": 5, "hour": 9}, utc_offset_hours=0) == "0 9 5 * ? *"


def test_daily_cron():
    assert cron_from_schedule({"daily": True, "hour": 7}, utc_offset_hours=0) == "0 7 * * ? *"


def test_cron_parity_with_build_trigger():
    pytest.importorskip("apscheduler")  # absent in the deployer-only .w10venv
    from scheduler import build_trigger

    cases = [
        ({"daily": True, "hour": 7}, "0 7 * * ? *"),
        ({"daily": True, "hour": 6, "minute": 30}, "30 6 * * ? *"),
        ({"day_of_week": "tuesday", "hour": 8}, "0 8 ? * 3 *"),
        ({"day_of_month": 2, "hour": 8}, "0 8 2 * ? *"),
        ({"monthly": True, "day": 5, "hour": 9}, "0 9 5 * ? *"),
    ]
    for schedule, expected in cases:
        assert cron_from_schedule(schedule, utc_offset_hours=0) == expected
        assert build_trigger(schedule) is not None  # the authority recognizes it too

    # interval_minutes is representable in apscheduler but NOT in EventBridge.
    assert build_trigger({"interval_minutes": 60}) is not None
    with pytest.raises(ValueError):
        cron_from_schedule({"interval_minutes": 7})


def test_utc_offset_applied_and_midnight_raises():
    assert cron_from_schedule({"daily": True, "hour": 7}, utc_offset_hours=8) == "0 15 * * ? *"
    with pytest.raises(ValueError):
        cron_from_schedule({"daily": True, "hour": 16}, utc_offset_hours=8)  # 24 exactly
    with pytest.raises(ValueError):
        cron_from_schedule({"daily": True, "hour": 18}, utc_offset_hours=8)  # crosses midnight


def _hours(field: str) -> list[int]:
    """Every hour a cron hour field names: ``7``, ``7-19``, ``0-3,15-23``, ``*``."""
    if field == "*":
        return list(range(24))
    out: list[int] = []
    for part in field.split(","):
        lo, _, hi = part.partition("-")
        out.extend(range(int(lo), int(hi or lo) + 1))
    return out


def test_all_derived_crons_safe_at_offset_8(jobs):
    # An interval schedule's hour field is a range list after the UTC shift
    # (core.schedule_cron); every hour it names must still be a real hour.
    for j in jobs:
        if j["cron6"]:
            hours = _hours(j["cron6"].split()[1])
            assert hours and all(0 <= h < 24 for h in hours), j



def test_script_jobs_present():
    names = {j["name"] for j in SCRIPT_JOBS}
    assert names == {
        "sipp-rag-index", "sipp-warehouse-rebuild", "sipp-oem-sync",
        "sipp-kpi-compute", "sipp-daily-digest",
    }
    for sj in SCRIPT_JOBS:
        assert len(sj["cron6"].split()) == 6, sj


def test_never_firing_cron_removed():
    """Live finding 2026-08-14: EventBridge REJECTS a never-firing cron
    ('will never schedule an invocation'). jobsPaused is implemented with the
    Schedule `state=DISABLED` field instead — no never-firing cron anywhere."""
    src = (_REPO / "infra" / "aws" / "__main__.py").read_text(encoding="utf-8")
    assert '"0 0 30 2 ? 2199"' not in src
    assert 'state=_schedule_state' in src
    assert '_schedule_state = "DISABLED" if jobs_paused else "ENABLED"' in src


def test_default_hours_mirror_build_trigger():
    assert cron_from_schedule({"daily": True}, utc_offset_hours=0) == "0 7 * * ? *"
    assert cron_from_schedule({"day_of_week": "monday"}, utc_offset_hours=0) == "0 8 ? * 2 *"
    assert cron_from_schedule({"day_of_month": 5}, utc_offset_hours=0) == "0 8 5 * ? *"
    assert cron_from_schedule({"monthly": True, "day": 5}, utc_offset_hours=0) == "0 8 5 * ? *"
