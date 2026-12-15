#!/usr/bin/env python3
"""
AI Office Manager — Background Scheduler
Reads office-config.json and fires agents on their configured schedules.
Runs as the `scheduler` service in docker-compose (Linux container).
"""

from __future__ import annotations

import json
import structlog
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from core.logging_config import configure_logging
configure_logging()

# config_loader, not a direct path: the tracked config/office-config.json is the
# sanitized template, whose notifications.email is CHANGE_ME@example.com. The
# scheduler read it directly and addressed the daily digest to the placeholder.
from core.config_loader import config_path as _config_path
from core.proc import agent_timeout, run_tree, scheduler_timeout
CONFIG_PATH = _config_path("office-config.json")
LOG_DIR = ROOT / "logs"

DOW_MAP = {
    "monday": "mon", "tuesday": "tue", "wednesday": "wed",
    "thursday": "thu", "friday": "fri", "saturday": "sat", "sunday": "sun",
}

def _log_event(msg: str, level: str = "info") -> None:
    """Emit a scheduler lifecycle event to the structured log (stdout → Docker logs)."""
    logger = structlog.get_logger("scheduler.event")
    {"info": logger.info, "warning": logger.warning, "error": logger.error}.get(
        level, logger.info)(msg)

def validate_installation() -> None:
    """Verify the scheduler is running from a complete repo checkout.

    If essential sibling files are missing (e.g. the repo was moved or this is
    a stale copy left behind by a previous install), exit immediately with a
    clear error rather than becoming a zombie that silently fails every job.
    """
    required = [
        ROOT / "office_manager.py",
        CONFIG_PATH,
        ROOT / "core",
    ]
    missing = [p for p in required if not p.exists()]
    if missing:
        log = structlog.get_logger("scheduler")
        log.error(
            "Scheduler is running from an incomplete or stale installation: %s. "
            "ROOT=%s. Exiting — check that the service points at the correct repo path.",
            [str(p) for p in missing],
            str(ROOT),
        )
        _log_event(
            f"FATAL: Scheduler startup aborted — missing files in {ROOT}. "
            f"Check service configuration.",
            "error",
        )
        sys.exit(1)


def setup_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"{datetime.now().strftime('%Y-%m-%d')}_scheduler.log"

def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_deploy_profile() -> dict:
    """Deploy profile (config/deploy.<name>.json), selected by DEPLOY_PROFILE.

    local (default): run everything with a schedule, including cloud-eligible
    agents. cloud: skip cloud-eligible agents (they run as Cloud Run Jobs).
    """
    name = os.environ.get("DEPLOY_PROFILE", "local").strip().lower() or "local"
    path = ROOT / "config" / f"deploy.{name}.json"
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"profile": name, "run_cloud_eligible_agents_locally": name == "local"}


def should_skip_agent(agent_cfg: dict, profile: dict) -> bool:
    """True when a cloud-eligible agent must not run on this scheduler."""
    return bool(agent_cfg.get("cloud_run", False)) and not profile.get(
        "run_cloud_eligible_agents_locally", True)

# Platform (non-agent) jobs and the Cloud Run job that does the same work in a
# cloud deployment (infra/gcp/gcp_joblist.py SCRIPT_JOBS). Under a profile that
# does not run cloud-eligible work locally they are skipped exactly like a
# cloud_run agent: after the W5 cutover the local scheduler kept registering
# all five, so every day they ran twice against production Cloud SQL (through
# the cloudsql-proxy sidecar) -- once in Cloud Run, once on the desktop.
PLATFORM_CLOUD_TWINS = {
    "warehouse_rebuild": "sipp-warehouse-rebuild",
    "oem_monitoring_sync": "sipp-oem-sync",
    "kpi_compute": "sipp-kpi-compute",
    "kpi_month_backfill": "sipp-kpi-backfill",
    "daily_digest": "sipp-daily-digest",
}


def should_skip_platform_job(job_id: str, profile: dict) -> bool:
    """True when a platform job has a cloud twin this scheduler must not double."""
    return job_id in PLATFORM_CLOUD_TWINS and not profile.get(
        "run_cloud_eligible_agents_locally", True)


def make_job(agent_key: str, extra_args: list | None = None):
    extra_args = extra_args or []

    def job():
        log = structlog.get_logger("scheduler")
        cmd = [sys.executable, str(ROOT / "office_manager.py"), "run", agent_key] + extra_args
        label = agent_key + (" " + " ".join(extra_args) if extra_args else "")
        log.info(f"Firing: {label}")
        _log_event(f"STARTED: {label}", "info")
        # Nobody is watching a cron firing. bank_downloader blocks for three
        # minutes per bank waiting for a human to complete MFA, so it needs to
        # be told — and it cannot infer this from stdin, because the dashboard
        # Launch button also runs it without stdin while a human IS at the
        # desktop (CLAUDE.md, Local Services).
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "SIPP_UNATTENDED": "1",
               "SIPP_TRIGGER": "scheduler"}
        # The agent enforces its own SIPP_AGENT_TIMEOUT; the scheduler waits
        # longer so the agent records its own TIMEOUT, and when it does not,
        # run_tree kills the whole process group rather than only the CLI.
        agent_secs = agent_timeout(environ=env)
        wait_secs = scheduler_timeout(agent_secs)
        try:
            result = run_tree(cmd, timeout=wait_secs, cwd=str(ROOT), env=env,
                              stdout=None, stderr=None)
            if result.timed_out:
                raise subprocess.TimeoutExpired(cmd, wait_secs)
            rc = result.returncode
            log.info(f"Finished: {label} → returncode {rc}")
            if rc == 0:
                _log_event(f"SUCCESS: {label} (exit 0)", "info")
            else:
                _log_event(f"FAILED: {label} (exit {rc})", "error")
        except subprocess.TimeoutExpired:
            log.error(f"Timeout: {label} exceeded {wait_secs}s")
            _log_event(f"TIMEOUT: {label} exceeded {wait_secs}s", "error")
        except Exception as exc:
            log.error(f"Error running {label}: {exc}")
            _log_event(f"ERROR: {label} — {exc}", "error")

    suffix = "_".join(a.strip("-") for a in extra_args) if extra_args else "main"
    job.__name__ = f"job_{agent_key}_{suffix}"
    return job

def build_trigger(schedule: dict):
    from apscheduler.triggers.cron import CronTrigger

    if schedule.get("daily"):
        return CronTrigger(hour=schedule.get("hour", 7), minute=schedule.get("minute", 0))
    if "day_of_week" in schedule:
        dow = DOW_MAP.get(schedule["day_of_week"].lower(), schedule["day_of_week"][:3].lower())
        return CronTrigger(day_of_week=dow, hour=schedule.get("hour", 8), minute=schedule.get("minute", 0))
    if "day_of_month" in schedule:
        return CronTrigger(day=schedule["day_of_month"], hour=schedule.get("hour", 8), minute=schedule.get("minute", 0))
    if schedule.get("monthly") and "day" in schedule:
        return CronTrigger(day=schedule["day"], hour=schedule.get("hour", 8), minute=schedule.get("minute", 0))
    if "interval_minutes" in schedule:
        from core.schedule_cron import interval_cron
        try:
            minute, hour = interval_cron(schedule)
            return CronTrigger(minute=minute, hour=hour)
        except ValueError:
            # An interval that does not divide the hour (7 min) has no cron
            # form; locally a plain interval trigger is still honest.
            from apscheduler.triggers.interval import IntervalTrigger
            return IntervalTrigger(minutes=schedule["interval_minutes"])
    return None

def make_warehouse_job():
    """Nightly warehouse rebuild so warehouse.db stays current."""
    def job():
        log = structlog.get_logger("scheduler.warehouse")
        ROOT_LOCAL = Path(__file__).parent
        sys.path.insert(0, str(ROOT_LOCAL))
        _log_event("STARTED: warehouse rebuild", "info")
        try:
            from core.warehouse_builder import WarehouseBuilder
            builder = WarehouseBuilder()
            report = builder.build()
            errors = report.get("errors", [])
            log.info("Warehouse rebuilt: %s | %ds | errors: %d",
                     {t: n for t, n in report["tables"].items()},
                     report["duration_secs"], len(errors))
            for err in errors:
                log.warning("  Warehouse error: %s", err)
            level = "warning" if errors else "info"
            _log_event(f"SUCCESS: warehouse rebuild ({report['duration_secs']:.0f}s, {len(errors)} errors)", level)
            # Persist last-run status to office_manager_db (read by dashboard)
            try:
                from core.job_status import write_status
                write_status("warehouse", "warning" if errors else "ok", {
                    "tables": report.get("tables", {}),
                    "duration_secs": round(report.get("duration_secs", 0), 1),
                    "errors": len(errors),
                })
            except Exception as exc:
                log.warning("Could not persist warehouse status: %s", exc)
        except Exception as exc:
            log.error("Warehouse rebuild failed: %s", exc)
            _log_event(f"ERROR: warehouse rebuild — {exc}", "error")

    job.__name__ = "job_warehouse_rebuild"
    return job

def make_oem_sync_job():
    """OEM monitoring sync — daily at 06:50."""
    def job():
        log = structlog.get_logger("scheduler.oem_sync")
        script = str(ROOT / "modules" / "om-manager" / "scripts" / "oem_adapter_ingest.py")
        _log_event("STARTED: OEM monitoring sync", "info")
        try:
            cmd = [sys.executable, script]
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run(cmd, cwd=str(ROOT), timeout=600, env=env,
                                    capture_output=True, text=True)
            rc = result.returncode
            stdout = (result.stdout or "")[:500]
            log.info("OEM sync completed: rc=%d stdout=%s", rc, stdout.strip())
            level = "warning" if rc != 0 else "info"
            _log_event(f"{'FAILED' if rc else 'SUCCESS'}: OEM monitoring sync (exit {rc})", level)
            try:
                from core.job_status import write_status
                write_status("oem_sync", "ok" if rc == 0 else "error", {
                    "returncode": rc, "stdout": stdout.strip(),
                })
            except Exception as exc:
                log.warning("Could not persist oem_sync status: %s", exc)
        except Exception as exc:
            log.error("OEM sync failed: %s", exc)
            _log_event(f"ERROR: OEM monitoring sync — {exc}", "error")

    job.__name__ = "job_oem_monitoring_sync"
    return job


def make_kpi_job():
    """KPI compute — daily at 07:20."""
    def job():
        log = structlog.get_logger("scheduler.kpi_compute")
        script = str(ROOT / "scripts" / "populate_performance_kpi.py")
        _log_event("STARTED: KPI compute", "info")
        try:
            cmd = [sys.executable, script]
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run(cmd, cwd=str(ROOT), timeout=600, env=env,
                                    capture_output=True, text=True)
            rc = result.returncode
            stdout = (result.stdout or "")[:500]
            log.info("KPI compute completed: rc=%d stdout=%s", rc, stdout.strip())
            level = "warning" if rc != 0 else "info"
            _log_event(f"{'FAILED' if rc else 'SUCCESS'}: KPI compute (exit {rc})", level)
            try:
                from core.job_status import write_status
                write_status("kpi_compute", "ok" if rc == 0 else "error", {
                    "returncode": rc, "stdout": stdout.strip(),
                })
            except Exception as exc:
                log.warning("Could not persist kpi_compute status: %s", exc)
        except Exception as exc:
            log.error("KPI compute failed: %s", exc)
            _log_event(f"ERROR: KPI compute — {exc}", "error")

    job.__name__ = "job_kpi_compute"
    return job


def make_kpi_month_job():
    """KPI monthly backfill — 2nd of month, full previous calendar month.

    PPA invoices generated on the 1st bill the prior month's delivered energy,
    so the prior month's logger KPIs must be complete before invoicing. This
    fills any days the daily job missed (gaps, late CF data) for that month."""
    def job():
        log = structlog.get_logger("scheduler.kpi_month")
        script = str(ROOT / "scripts" / "populate_performance_kpi.py")
        _log_event("STARTED: KPI monthly backfill", "info")
        try:
            cmd = [sys.executable, script, "--prev-month"]
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run(cmd, cwd=str(ROOT), timeout=1800, env=env,
                                    capture_output=True, text=True)
            rc = result.returncode
            stdout = (result.stdout or "")[:500]
            log.info("KPI monthly backfill completed: rc=%d stdout=%s", rc, stdout.strip())
            level = "warning" if rc != 0 else "info"
            _log_event(f"{'FAILED' if rc else 'SUCCESS'}: KPI monthly backfill (exit {rc})", level)
            try:
                from core.job_status import write_status
                write_status("kpi_month_backfill", "ok" if rc == 0 else "error", {
                    "returncode": rc, "stdout": stdout.strip(),
                })
            except Exception as exc:
                log.warning("Could not persist kpi_month_backfill status: %s", exc)
        except Exception as exc:
            log.error("KPI monthly backfill failed: %s", exc)
            _log_event(f"ERROR: KPI monthly backfill — {exc}", "error")

    job.__name__ = "job_kpi_month_backfill"
    return job


def make_digest_job(cfg: dict):
    """Build a job that prints a daily run summary to the log."""

    def job():
        log = structlog.get_logger("scheduler.digest")
        ROOT_LOCAL = Path(__file__).parent
        sys.path.insert(0, str(ROOT_LOCAL))
        try:
            from core.run_history import RunHistory
            history = RunHistory()
            stats = history.get_stats()
            runs_today = [
                r for r in history.get_recent_runs(limit=50)
                if r.get("started_at", "").startswith(datetime.now().strftime("%Y-%m-%d"))
            ]
            log.info("=" * 55)
            log.info("  DAILY DIGEST — %s", datetime.now().strftime("%Y-%m-%d"))
            log.info("  Total runs today: %d", len(runs_today))
            for r in runs_today:
                log.info("    %s  %-28s  %s", r.get("status", "?"), r.get("agent_name", ""), r.get("headline", ""))
            log.info("  Lifetime: %d total | %d%% OK | %d action-needed",
                     stats["total_runs"], stats["success_rate"], stats["action_needed"])
            log.info("=" * 55)
        except Exception as exc:
            log.error("Digest failed: %s", exc)

    job.__name__ = "job_daily_digest"
    return job

def register_jobs(scheduler, cfg: dict) -> int:
    log = structlog.get_logger("scheduler")
    count = 0

    profile = load_deploy_profile()

    log.info(f"  Deploy profile: {profile.get('profile')}")

    for key, agent_cfg in cfg["agents"].items():
        schedule = agent_cfg.get("schedule")
        if not schedule:
            continue

        # Skip cloud-deployed agents — they are triggered by Cloud Scheduler
        if should_skip_agent(agent_cfg, profile):
            log.info(f"  {agent_cfg['name']:<35} SKIPPED (cloud-eligible; profile={profile.get('profile')})")
            continue

        trigger = build_trigger(schedule)
        if trigger is None:
            log.warning(f"Unrecognised schedule for '{key}': {schedule}")
            continue

        scheduler.add_job(
            make_job(key), trigger,
            id=key, name=agent_cfg["name"], misfire_grace_time=86400, coalesce=True,
            max_instances=1,
        )
        log.info(f"  {agent_cfg['name']:<35} {schedule.get('description', '')}")
        count += 1

        for i, sub in enumerate(agent_cfg.get("sub_schedules", [])):
            sub_trigger = build_trigger(sub)
            if sub_trigger is None:
                continue

            # Read extra args directly from the config (explicit, no string-matching
            # on the script filename). Falls back to empty for sub_schedules without
            # an "args" key.
            extra: list[str] = sub.get("args", [])

            sub_id = f"{key}_sub{i}"
            scheduler.add_job(
                make_job(key, extra), sub_trigger,
                id=sub_id, name=sub.get("description", sub_id), misfire_grace_time=86400, coalesce=True,
                max_instances=1,
            )
            log.info(f"  {'  +-- ' + sub.get('description', sub_id):<35}")
            count += 1

    from apscheduler.triggers.cron import CronTrigger as CT

    def _platform(job_id: str, func, trigger, name: str, when: str) -> None:
        nonlocal count
        if should_skip_platform_job(job_id, profile):
            log.info(f"  {name:<35} SKIPPED (cloud job {PLATFORM_CLOUD_TWINS[job_id]}; "
                     f"profile={profile.get('profile')})")
            return
        scheduler.add_job(func, trigger, id=job_id, name=name,
                          misfire_grace_time=86400, coalesce=True)
        log.info(f"  {name:<35} {when}")
        count += 1

    # Morning warehouse rebuild (7 AM — after computer wakes)
    _platform("warehouse_rebuild", make_warehouse_job(), CT(hour=7, minute=0),
              "Warehouse rebuild", "daily at 07:00")
    # OEM monitoring sync (06:50 — before om_manager at 07:00)
    _platform("oem_monitoring_sync", make_oem_sync_job(), CT(hour=6, minute=50),
              "OEM monitoring sync", "daily at 06:50")
    # KPI compute (07:20 — after warehouse rebuild at 07:00)
    _platform("kpi_compute", make_kpi_job(), CT(hour=7, minute=20),
              "KPI compute", "daily at 07:20")
    # KPI monthly backfill (2nd of month at 05:00 — full previous month,
    # complete before PPA invoicing runs on the 2nd)
    _platform("kpi_month_backfill", make_kpi_month_job(), CT(day=2, hour=5, minute=0),
              "KPI monthly backfill", "2nd of month at 05:00")

    # Daily digest job
    notif = cfg.get("notifications", {})
    if notif.get("send_daily_digest", False):
        digest_hour = notif.get("digest_hour", 18)
        _platform("daily_digest", make_digest_job(cfg), CT(hour=digest_hour, minute=0),
                  "Daily digest", f"at {digest_hour:02d}:00")

    return count

# Liveness heartbeat — an interval job refreshes this file so the container
# healthcheck can tell a *running* scheduler from a hung one (the process is
# PID 1, so process death is already handled by Docker restart; staleness is the
# real failure mode). Lives next to service_starts.json, which main() already
# writes successfully, so the path is known-writable.
HEARTBEAT_FILE = ROOT / "db" / "scheduler_heartbeat"
HEARTBEAT_INTERVAL_SECS = 60


def _write_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        HEARTBEAT_FILE.write_text(str(datetime.now().timestamp()), encoding="utf-8")
    except Exception:
        pass  # never let the heartbeat crash the scheduler loop


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    # Fail fast if essential files are missing — prevents zombie schedulers
    # when the repo is moved and a stale service still points at the old path.
    validate_installation()

    setup_logging()
    log = structlog.get_logger("scheduler")

    try:
        from apscheduler.schedulers.blocking import BlockingScheduler
    except ImportError:
        log.error("APScheduler not installed. Run: pip install apscheduler")
        sys.exit(1)

    cfg = load_config()

    # Write startup timestamp so the dashboard can display "scheduler up since…"
    try:
        service_starts_path = ROOT / "db" / "service_starts.json"
        service_starts_path.parent.mkdir(parents=True, exist_ok=True)
        with open(service_starts_path, "w", encoding="utf-8") as f:
            json.dump({"scheduler_started_at": datetime.now().isoformat()}, f)
        log.info("Wrote scheduler start time to db/service_starts.json")
    except Exception as exc:
        log.warning(f"Could not write service_starts.json: {exc}")

    if not cfg.get("schedule_enabled", True):
        log.warning("Scheduling disabled in config (schedule_enabled=false). Exiting.")
        sys.exit(0)

    tz = cfg.get("timezone", "America/New_York")
    scheduler = BlockingScheduler(timezone=tz)

    log.info("=" * 55)
    log.info("  AI Office Manager — Scheduler")
    log.info(f"  Timezone : {tz}")
    log.info("  Jobs:")
    count = register_jobs(scheduler, cfg)
    log.info(f"  Total    : {count} jobs registered")
    log.info("=" * 55)

    # Liveness heartbeat: write once now (so the healthcheck passes immediately)
    # then refresh on an interval to prove the scheduler loop is alive.
    _write_heartbeat()
    scheduler.add_job(_write_heartbeat, "interval",
                      seconds=HEARTBEAT_INTERVAL_SECS, id="heartbeat",
                      replace_existing=True)

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("Scheduler stopped.")

if __name__ == "__main__":
    main()
