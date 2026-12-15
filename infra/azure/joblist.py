"""Azure job derivation — SDK-free so CI can test it without pulumi-azure-native.

The cloud job list is DERIVED from config/office-config.json (`cloud_run: true`),
never hardcoded. The old literal `_JOBS` list had 8 entries against 21
cloud-eligible agents; the standing guard in tests/unit/test_azure_joblist.py
asserts the derived set equals the config-derived eligibility set.

`load_agents()` goes through core.config_loader.get_config("office-config") —
never a direct `config/` read, which would silently return the tracked
CHANGE_ME placeholders.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Repo root on sys.path so core.config_loader resolves when Pulumi runs this
# file directly (cwd = infra/azure).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config_loader import get_config  # noqa: E402

# Office-config day_of_week names -> Container Apps cron day numbers (0=Sunday).
_DOW_NUM = {
    "monday": 1, "tuesday": 2, "wednesday": 3,
    "thursday": 4, "friday": 5, "saturday": 6, "sunday": 0,
}


def load_agents() -> dict:
    """Load office-config.json agents via the canonical config loader."""
    cfg = get_config("office-config") or {}
    return cfg.get("agents", {}) or {}


def job_name(agent_key: str) -> str:
    """Build a Container Apps job name: 2-32 chars, lowercase, dashes, no trailing dash."""
    name = f"sipp-{agent_key.lower().replace('_', '-')}"
    if len(name) > 32:
        raise ValueError(f"derived job name {name} exceeds Container Apps' 32-char limit")
    if name.endswith("-"):
        raise ValueError(f"derived job name {name} ends with a dash")
    return name


def cron_from_schedule(schedule: dict | None, utc_offset_hours: int = 8) -> str:
    """Render a Container Apps cron from an office-config schedule object.

    Mirrors scheduler.py::build_trigger (the repo's single authority on
    interpreting a `schedule` object: daily / day_of_week / day_of_month /
    monthly+day / interval_minutes). Container Apps schedule triggers are
    UTC-only — there is no `time_zone` field — so the local wall-clock hour is
    shifted by scheduleUtcOffsetHours (owner decision 2026-08-12: +8, accept
    one hour of DST drift).

    Raises instead of emitting a cron when ``hour + offset >= 24``: a cron
    cannot express a time that crossed midnight without shifting its
    day_of_week / day_of_month field, which would silently fire a day late.
    Every current schedule is hour 6-14 so a pure shift is safe today; the
    raise is what keeps it safe when an evening agent is added.
    """
    if not schedule:
        raise ValueError("cron_from_schedule called with no schedule (use Manual trigger)")
    if "interval_minutes" in schedule:
        # Every day, so a UTC shift past midnight moves no day field.
        from core.schedule_cron import interval_cron
        minutes, hours = interval_cron(schedule, utc_offset_hours)
        return f"{minutes} {hours} * * *"
    # Default hours mirror build_trigger exactly: daily defaults to 7, every
    # other shape to 8. Every current schedule sets `hour` explicitly, so this
    # is parity insurance, not a live behavior change.
    default_hour = 7 if schedule.get("daily") else 8
    hour = int(schedule.get("hour", default_hour))
    minute = int(schedule.get("minute", 0))
    shifted = hour + utc_offset_hours
    if shifted >= 24:
        raise ValueError(
            f"schedule hour {hour} + utc_offset {utc_offset_hours} >= 24: a cron "
            "cannot express a time that crosses midnight without shifting the day "
            f"field. Move the agent to an hour < {24 - utc_offset_hours} or lower "
            "scheduleUtcOffsetHours."
        )
    if schedule.get("daily"):
        return f"{minute} {shifted} * * *"
    if "day_of_week" in schedule:
        dow = _DOW_NUM.get(schedule["day_of_week"].lower())
        if dow is None:
            dow = schedule["day_of_week"][:3].lower()  # Container Apps accepts 3-letter names
        return f"{minute} {shifted} * * {dow}"
    if "day_of_month" in schedule:
        return f"{minute} {shifted} {int(schedule['day_of_month'])} * *"
    if schedule.get("monthly") and "day" in schedule:
        return f"{minute} {shifted} {int(schedule['day'])} * *"
    raise ValueError(f"unrecognized schedule shape: {schedule}")


def cloud_jobs(agents: dict, utc_offset_hours: int = 8) -> list[dict]:
    """Derive Container Apps Jobs from the office-config agents.

    Returns one job per agent with ``cloud_run: true`` (21 today). Agents with
    ``schedule: null`` (debt_register, tax_equity, sale_leaseback,
    lender_packager) get a Manual trigger. om_weekly and om_threads are ordinary
    agents here: Container Apps schedule triggers have no override channel, so
    each needs its own Job with AGENT_MODULE set (GCP reused sipp-om-manager
    through the Cloud Scheduler HTTP body, which Container Apps cannot do).
    """
    jobs = []
    for key, agent in sorted(agents.items()):
        if agent.get("cloud_run") is not True:
            continue
        schedule = agent.get("schedule") or None
        jobs.append({
            "key": key,
            "name": job_name(key),
            "schedule": schedule,
            "cron": cron_from_schedule(schedule, utc_offset_hours) if schedule else None,
            "trigger": "Schedule" if schedule else "Manual",
            "replica_timeout": 3600 if key in ("om_manager", "lender_packager") else 1800,
            "agent_module": key,
        })
    return jobs


# script-jobs GCP declares separately (infra/gcp/__main__.py): scheduler.py
# equivalents with no AGENT_MODULE — the container runs `args` directly
# (cloud-entrypoint.sh execs "$@" when AGENT_MODULE is unset). Crons carried
# verbatim from GCP's _SCHEDULES: these are NOT office-config schedules, so the
# UTC-offset rule applies only to derived agent jobs.
SCRIPT_JOBS = [
    {"name": "sipp-rag-index",          "args": ["python3", "scripts/rag_index.py", "--incremental"],
     "cron": "0 3 * * *", "replica_timeout": 600},
    {"name": "sipp-warehouse-rebuild",  "args": ["python3", "scripts/run_warehouse.py"],
     "cron": "0 7 * * *", "replica_timeout": 900},
    {"name": "sipp-oem-sync",           "args": ["python3", "modules/om-manager/scripts/oem_adapter_ingest.py"],
     "cron": "50 6 * * *", "replica_timeout": 900},
    {"name": "sipp-kpi-compute",        "args": ["python3", "scripts/populate_performance_kpi.py"],
     "cron": "20 7 * * *", "replica_timeout": 900},
    {"name": "sipp-daily-digest",       "args": ["python3", "scripts/run_daily_digest.py"],
     "cron": "0 18 * * *", "replica_timeout": 600},
]
