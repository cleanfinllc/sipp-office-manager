"""Job derivation tests — against the REAL config/office-config.json.

The standing guard: the derived key set must equal
``{k for k,v in agents.items() if v.get("cloud_run") is True}`` — 21 today.
That is what stops the 8-vs-21 gap recurring when an agent is added.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_AZURE_DIR = _REPO / "infra" / "azure"
sys.path.insert(0, str(_AZURE_DIR))
sys.path.insert(0, str(_REPO))  # core.config_loader

from joblist import SCRIPT_JOBS, cloud_jobs, cron_from_schedule, job_name, load_agents  # noqa: E402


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
    for j in jobs:
        assert re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", j["name"]), j["name"]
        assert 2 <= len(j["name"]) <= 32, j["name"]
        assert not j["name"].endswith("-"), j["name"]


def test_longest_job_name_within_limit():
    # sipp-curtailment-tracker is the longest derived name today.
    assert len(job_name("curtailment_tracker")) <= 32


def test_cron_parity_with_build_trigger():
    pytest.importorskip("apscheduler")  # absent in the deployer-only .w10venv
    from scheduler import build_trigger

    cases = [
        ({"daily": True, "hour": 7}, "0 7 * * *"),
        ({"daily": True, "hour": 6, "minute": 30}, "30 6 * * *"),
        ({"day_of_week": "tuesday", "hour": 8}, "0 8 * * 2"),
        ({"day_of_month": 2, "hour": 8}, "0 8 2 * *"),
        ({"monthly": True, "day": 5, "hour": 9}, "0 9 5 * *"),
    ]
    for schedule, expected in cases:
        assert cron_from_schedule(schedule, utc_offset_hours=0) == expected
        assert build_trigger(schedule) is not None  # the authority recognizes it too

    # interval_minutes is representable in apscheduler but NOT in Container Apps.
    assert build_trigger({"interval_minutes": 60}) is not None
    with pytest.raises(ValueError):
        cron_from_schedule({"interval_minutes": 7})


def test_utc_offset_applied_and_midnight_raises():
    assert cron_from_schedule({"daily": True, "hour": 7}, utc_offset_hours=8) == "0 15 * * *"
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
        if j["cron"]:
            hours = _hours(j["cron"].split()[1])
            assert hours and all(0 <= h < 24 for h in hours), j



def test_script_jobs_present():
    names = {j["name"] for j in SCRIPT_JOBS}
    assert names == {
        "sipp-rag-index", "sipp-warehouse-rebuild", "sipp-oem-sync",
        "sipp-kpi-compute", "sipp-daily-digest",
    }


def test_default_hours_mirror_build_trigger():
    """build_trigger defaults `daily` to hour 7 and every other shape to 8 —
    the Azure cron must not quietly run a default-hour agent at a different
    local time than the scheduler would."""
    assert cron_from_schedule({"daily": True}, utc_offset_hours=0) == "0 7 * * *"
    assert cron_from_schedule({"day_of_week": "monday"}, utc_offset_hours=0) == "0 8 * * 1"
    assert cron_from_schedule({"day_of_month": 5}, utc_offset_hours=0) == "0 8 5 * *"
    assert cron_from_schedule({"monthly": True, "day": 5}, utc_offset_hours=0) == "0 8 5 * *"
