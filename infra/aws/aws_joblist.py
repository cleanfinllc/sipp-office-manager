"""AWS job derivation — SDK-free so CI can test it without pulumi-aws.

The cloud job list is DERIVED from config/office-config.json (`cloud_run: true`),
never hardcoded — the same standing guard as infra/azure/joblist.py. The
standing test (tests/unit/test_aws_joblist.py) asserts the derived set equals
the config-derived eligibility set.

Cron dialect is EventBridge Scheduler's, which differs from BOTH GCP (Cloud
Scheduler) and Azure (Container Apps):

  * 6 fields:  minute hour day-of-month month day-of-week year
    (Azure/Cloud Scheduler are 5 fields).
  * day-of-week is numbered 1=Sunday .. 7=Saturday (Azure Container Apps is
    0=Sunday; apscheduler is 0=Monday).
  * When day-of-month is a value, day-of-week MUST be `?` and vice versa.
  * Year field is required; `*` = every year.

Verified against
https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html
on 2026-08-13 (Perplexity + direct fetch).

`load_agents()` goes through core.config_loader.get_config("office-config") —
never a direct `config/` read, which would silently return the tracked
CHANGE_ME placeholders.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Repo root on sys.path so core.config_loader resolves when Pulumi runs this
# file directly (cwd = infra/aws).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config_loader import get_config

# Office-config day_of_week names -> EventBridge day numbers (1=Sunday).
_DOW_NUM = {
    "sunday": 1, "monday": 2, "tuesday": 3, "wednesday": 4,
    "thursday": 5, "friday": 6, "saturday": 7,
}

# EventBridge requires `?` in the day-of-week field when day-of-month is set.
_ANY_DOW = "?"
_ANY_DOM = "*"


def load_agents() -> dict:
    """Load office-config.json agents via the canonical config loader."""
    cfg = get_config("office-config") or {}
    return cfg.get("agents", {}) or {}


def aws_job_name(agent_key: str) -> str:
    """EventBridge schedule name: 1-64 chars matching [a-zA-Z0-9_.-]+."""
    name = f"sipp-{agent_key.lower().replace('_', '-')}"
    if len(name) > 64:
        raise ValueError(f"derived schedule name {name} exceeds EventBridge's 64-char limit")
    return name


def cron_from_schedule(schedule: dict | None, utc_offset_hours: int = 8) -> str:
    """Render an EventBridge 6-field cron from an office-config schedule object.

    Mirrors scheduler.py::build_trigger (the repo's single authority on
    interpreting a `schedule` object: daily / day_of_week / day_of_month /
    monthly+day / interval_minutes). EventBridge Scheduler evaluates in UTC
    (or a timezone you specify per schedule; we stay UTC and shift like Azure
    by scheduleUtcOffsetHours, owner decision 2026-08-12: +8, accept one hour
    of DST drift).

    Raises instead of emitting a cron when ``hour + offset >= 24``: a cron
    cannot express a time that crossed midnight without shifting its
    day_of_week / day_of_month field, which would silently fire a day late.

    Returns the raw 6-field string (no ``cron(...)`` wrapper); callers wrap it.
    """
    if not schedule:
        raise ValueError("cron_from_schedule called with no schedule (use Manual trigger)")
    if "interval_minutes" in schedule:
        # Every day, so a shift past midnight moves no day field (see
        # core.schedule_cron); EventBridge evaluates in UTC.
        from core.schedule_cron import interval_cron
        minutes, hours = interval_cron(schedule, utc_offset_hours)
        return f"{minutes} {hours} * * {_ANY_DOW} *"
    default_hour = 7 if schedule.get("daily") else 8
    hour = int(schedule.get("hour", default_hour))
    minute = int(schedule.get("minute", 0))
    shifted = hour + utc_offset_hours
    if shifted >= 24:
        raise ValueError(
            f"schedule hour {hour} + utc_offset {utc_offset_hours} >= 24: an EventBridge "
            "cron cannot express a time that crossed midnight without shifting the day "
            f"field. Move the agent to an hour < {24 - utc_offset_hours} or lower "
            "scheduleUtcOffsetHours."
        )
    if schedule.get("daily"):
        return f"{minute} {shifted} * * {_ANY_DOW} *"
    if "day_of_week" in schedule:
        dow = _DOW_NUM.get(schedule["day_of_week"].lower())
        if dow is None:
            raise ValueError(f"unrecognized day_of_week: {schedule['day_of_week']}")
        # Quartz rule: when day-of-week is a value, day-of-month MUST be `?`.
        return f"{minute} {shifted} ? * {dow} *"
    if "day_of_month" in schedule:
        return f"{minute} {shifted} {int(schedule['day_of_month'])} * {_ANY_DOW} *"
    if schedule.get("monthly") and "day" in schedule:
        return f"{minute} {shifted} {int(schedule['day'])} * {_ANY_DOW} *"
    raise ValueError(f"unrecognized schedule shape: {schedule}")

def cloud_jobs(agents: dict, utc_offset_hours: int = 8) -> list[dict]:
    """Derive EventBridge Scheduler jobs from the office-config agents.

    One schedule per agent with ``cloud_run: true`` (21 today). Agents with
    ``schedule: null`` (debt_register, tax_equity, sale_leaseback,
    lender_packager) get a Manual entry (no EventBridge schedule; the deployer
    exposes them as ad-hoc RunTask invocations). om_weekly and om_threads are
    ordinary agents: each EventBridge schedule gets its own RunTask target with
    the AGENT_MODULE override, mirroring how GCP reused sipp-om-manager.
    """
    jobs = []
    for key, agent in sorted(agents.items()):
        if agent.get("cloud_run") is not True:
            continue
        schedule = agent.get("schedule") or None
        jobs.append({
            "key": key,
            "name": aws_job_name(key),
            "schedule": schedule,
            "cron6": cron_from_schedule(schedule, utc_offset_hours) if schedule else None,
            "trigger": "Schedule" if schedule else "Manual",
            "agent_module": key,
        })
    return jobs


# script-jobs GCP declares separately (infra/gcp/__main__.py): scheduler.py
# equivalents with no AGENT_MODULE — the container runs `args` directly
# (cloud-entrypoint.sh execs "$@" when AGENT_MODULE is unset). Crons converted
# from GCP's _SCHEDULES to the EventBridge 6-field dialect (raw fields, wrapped
# by callers); NOT office-config schedules, so the UTC-offset rule applies only
# to derived agent jobs (same decision as the Azure leg).
SCRIPT_JOBS = [
    {"name": "sipp-rag-index",          "args": ["python3", "scripts/rag_index.py", "--incremental"],
     "cron6": "0 3 * * ? *"},
    {"name": "sipp-warehouse-rebuild",  "args": ["python3", "scripts/run_warehouse.py"],
     "cron6": "0 7 * * ? *"},
    {"name": "sipp-oem-sync",           "args": ["python3", "modules/om-manager/scripts/oem_adapter_ingest.py"],
     "cron6": "50 6 * * ? *"},
    {"name": "sipp-kpi-compute",        "args": ["python3", "scripts/populate_performance_kpi.py"],
     "cron6": "20 7 * * ? *"},
    {"name": "sipp-daily-digest",       "args": ["python3", "scripts/run_daily_digest.py"],
     "cron6": "0 18 * * ? *"},
]

