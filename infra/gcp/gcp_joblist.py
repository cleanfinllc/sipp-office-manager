"""GCP job derivation — SDK-free so CI can test it without pulumi-gcp.

The Cloud Run job list and Cloud Scheduler triggers are DERIVED from
config/office-config.json (`cloud_run: true`), never hardcoded — the same
standing guard as infra/azure/joblist.py and infra/aws/aws_joblist.py. The
standing test (tests/unit/test_gcp_joblist.py) asserts the derived set equals
the config-derived eligibility set.

The hand-maintained ``_JOBS`` / ``_SCHEDULES`` literals this replaces had
already drifted: sipp-ppa-invoicing fired at 09:00 while office-config (and
the local scheduler.py, the production runtime) said 08:00.

Cron dialect is Cloud Scheduler's plain 5-field unix cron evaluated in the
schedule's own ``time_zone`` (America/Los_Angeles here) — so, unlike the
AWS/Azure legs, there is NO UTC shift: office-config hours pass through
verbatim, and day-of-week is 0=Sunday .. 6=Saturday.

``load_agents()`` goes through core.config_loader.get_config("office-config")
— never a direct ``config/`` read, which would silently return the tracked
CHANGE_ME placeholders.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Repo root on sys.path so core.config_loader resolves when Pulumi runs this
# file directly (cwd = infra/gcp).
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.config_loader import get_config
from core.gcp_jobs import SHARED_JOB, gcp_job_name  # noqa: F401 — one definition,
# owned by core (baked into images); this deploy-time module re-exports it. The
# local copies that used to live here are what let the dashboard's trigger map
# drift from the jobs Pulumi creates (F-4), and a runtime import of THIS file
# is impossible in a container (.dockerignore excludes infra/).

# Office-config day_of_week names -> unix cron day numbers (0=Sunday).
_DOW_NUM = {
    "sunday": 0, "monday": 1, "tuesday": 2, "wednesday": 3,
    "thursday": 4, "friday": 5, "saturday": 6,
}

# Scheduler trigger names that predate the derivation and must stay stable —
# renaming a Cloud Scheduler job forces a delete+create on every deploy and
# breaks any runbook that pauses/resumes by name.
_SCHEDULE_NAME_OVERRIDES = {
    "om_manager":         "sipp-om-daily",
    "om_threads":         "sipp-om-threads",
    "om_weekly":          "sipp-om-weekly",
    "om_case_agent":      "sipp-om-case-poll",
    "sipp-warehouse-rebuild": "sipp-warehouse",
}


def load_agents() -> dict:
    """Load office-config.json agents via the canonical config loader."""
    cfg = get_config("office-config") or {}
    return cfg.get("agents", {}) or {}


def cron5_from_schedule(schedule: dict | None) -> str:
    """Render a Cloud Scheduler 5-field cron from an office-config schedule.

    Mirrors scheduler.py::build_trigger (the repo's single authority on
    interpreting a ``schedule`` object: daily / day_of_week / day_of_month /
    monthly+day / interval_minutes), including its default hours (7 for
    daily, 8 otherwise). Local time — the Cloud Scheduler job carries the
    timezone, so no UTC shift.
    """
    if not schedule:
        raise ValueError("cron5_from_schedule called with no schedule (job is on-demand)")
    minute = int(schedule.get("minute", 0))
    if schedule.get("daily"):
        return f"{minute} {int(schedule.get('hour', 7))} * * *"
    hour = int(schedule.get("hour", 8))
    if "day_of_week" in schedule:
        dow = _DOW_NUM.get(str(schedule["day_of_week"]).lower())
        if dow is None:
            raise ValueError(f"unrecognized day_of_week: {schedule['day_of_week']}")
        return f"{minute} {hour} * * {dow}"
    if "day_of_month" in schedule:
        return f"{minute} {hour} {int(schedule['day_of_month'])} * *"
    if schedule.get("monthly") and "day" in schedule:
        return f"{minute} {hour} {int(schedule['day'])} * *"
    if "interval_minutes" in schedule:
        from core.schedule_cron import interval_cron
        minutes, hours = interval_cron(schedule)       # local time, no shift
        return f"{minutes} {hours} * * *"
    raise ValueError(f"unrecognized schedule shape: {schedule}")


def cloud_jobs(agents: dict) -> list[dict]:
    """Derive the Cloud Run job list: one job per ``cloud_run: true`` agent,
    minus the SHARED_JOB riders (19 today for 21 eligible agents)."""
    jobs = []
    for key, agent in sorted(agents.items()):
        if agent.get("cloud_run") is not True or key in SHARED_JOB:
            continue
        jobs.append({"key": key, "name": gcp_job_name(key), "agent_module": key})
    return jobs


def cloud_schedules(agents: dict) -> list[dict]:
    """Derive Cloud Scheduler triggers for every scheduled eligible agent.

    Riders (SHARED_JOB) get an ``agent_module`` override so the trigger fires
    the host job as the riding agent. Agents with ``schedule: null`` are
    on-demand: a job with no trigger.
    """
    out = []
    for key, agent in sorted(agents.items()):
        if agent.get("cloud_run") is not True:
            continue
        schedule = agent.get("schedule") or None
        if not schedule:
            continue
        out.append({
            "key": key,
            "name": _SCHEDULE_NAME_OVERRIDES.get(key, gcp_job_name(key)),
            "cron": cron5_from_schedule(schedule),
            "job": gcp_job_name(key),
            "agent_module": key if key in SHARED_JOB else None,
        })
    return out + EXTRA_SCHEDULES


# Script jobs: scheduler.py-internal equivalents with no AGENT_MODULE — the
# container runs ``args`` directly (cloud-entrypoint.sh execs "$@" when
# AGENT_MODULE is unset). Not office-config agents, so they are declared here
# as the single source both the Pulumi program and the parity test read.
# (name, args, memory, timeout_sec, cron5 or None)
SCRIPT_JOBS = [
    ("sipp-rag-index",         ["python3", "scripts/rag_index.py", "--incremental"],
     "512Mi", 600, "0 3 * * *"),
    ("sipp-warehouse-rebuild", ["python3", "scripts/run_warehouse.py"],
     "512Mi", 900, "10 7 * * *"),
    ("sipp-oem-sync",          ["python3", "modules/om-manager/scripts/oem_adapter_ingest.py"],
     "512Mi", 900, "50 6 * * *"),
    # Default run = trailing 7 days ending yesterday (idempotent upsert), so a
    # day the feed missed heals within a week. Timeout raised with the window.
    ("sipp-kpi-compute",       ["python3", "scripts/populate_performance_kpi.py"],
     "512Mi", 1800, "20 7 * * *"),
    # Whole previous calendar month, 2nd at 07:30 -- the cloud twin of the local
    # scheduler's make_kpi_month_job. It existed only locally, so after the
    # cutover a KPI day missed past the window stayed missing forever, and the
    # meter true-up (which needs EVERY day of the month) compared against a
    # month with holes. Runs after the daily job (07:20) and before invoicing.
    ("sipp-kpi-backfill",      ["python3", "scripts/populate_performance_kpi.py", "--prev-month"],
     "512Mi", 3000, "30 7 2 * *"),
    ("sipp-daily-digest",      ["python3", "scripts/run_daily_digest.py"],
     "512Mi", 600, "0 18 * * *"),
    # Gmail AR/AP routing sweep. Filters never run on OUTBOUND mail and never
    # run retroactively, so roughly a third of the PPA-invoice corpus (the
    # invoices we issue) is unreachable by any filter — this is what labels it.
    # 2nd of the month at 06:35 (staggered off infra_check at 06:30), shortly after the monthly invoice batch lands
    # and before ap_checker's Monday run. --sweep only: filter reconciliation is
    # a deploy-time action, not a scheduled one.
    ("sipp-gmail-intake-sweep", ["python3", "scripts/gmail_intake.py", "--sweep", "--audit"],
     "512Mi", 900, "35 6 2 * *"),
    # Report-only autonomous test agent: drives the dashboard through the
    # public IAP route in headless Chromium (already in the jobs image),
    # correlates telemetry, and records findings — NO remediation, NO
    # deploys, NO traffic changes from inside the cloud. Exit 0 = corpus
    # clean; exit 2 = findings recorded (the job shows failed, which is the
    # correct attention signal). Daily at 04:30, before the 06:00 agents.
    ("sipp-autotest",          ["python3", "-m", "tests.autonomous.orchestrator",
                                "--no-remediate"],
     "2Gi", 5400, "30 4 * * *"),
]


# The case agent's 15-minute poll is DERIVED from its office-config schedule
# (interval_minutes + minute + start_hour/end_hour -> core.schedule_cron), like
# every other agent. It used to be a hand-written entry here because
# cron5_from_schedule refused intervals, which also made the AWS/Azure
# derivations raise on the template config. Kept (empty) so importers of the
# name keep working.
EXTRA_SCHEDULES: list[dict] = []


def script_schedules() -> list[dict]:
    """Scheduler triggers for the script jobs, same shape as cloud_schedules()."""
    return [
        {"key": name, "name": _SCHEDULE_NAME_OVERRIDES.get(name, name),
         "cron": cron, "job": name, "agent_module": None}
        for name, _args, _mem, _timeout, cron in SCRIPT_JOBS
        if cron
    ]
