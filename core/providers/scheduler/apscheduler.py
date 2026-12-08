"""APSchedulerProvider — wraps APScheduler BlockingScheduler into the SchedulerProvider interface."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from .base import SchedulerProvider

_PROJECT_ROOT = Path(__file__).resolve().parents[3]

class APSchedulerProvider(SchedulerProvider):
    """Local scheduler backed by APScheduler.

    Each agent is scheduled as a cron job that calls
    `python office_manager.py run <agent_key>` in the project root.
    """

    def __init__(self, timezone: str = "America/Los_Angeles") -> None:
        try:
            from apscheduler.schedulers.blocking import BlockingScheduler
        except ImportError as exc:
            raise ImportError(
                "apscheduler not installed. Run: pip install apscheduler"
            ) from exc
        self._scheduler = BlockingScheduler(timezone=timezone)

    # ── SchedulerProvider interface ───────────────────────────────────────────

    def schedule_agent(
        self,
        agent_key: str,
        schedule: str,
        description: str = "",
    ) -> str:
        """Add a cron job for the given agent.

        Args:
            agent_key: Agent key as registered in office-config.json.
            schedule: Standard 5-field cron expression (e.g. "0 8 * * 2").
            description: Human-readable label shown in list_schedules().

        Returns:
            APScheduler job ID (same as agent_key).
        """
        parts = schedule.split()
        if len(parts) != 5:
            raise ValueError(
                f"Invalid cron expression {schedule!r} — expected 5 space-separated fields."
            )
        minute, hour, day, month, day_of_week = parts

        job = self._scheduler.add_job(
            _run_agent,
            trigger="cron",
            args=[agent_key],
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=day_of_week,
            id=agent_key,
            name=description or agent_key,
            replace_existing=True,
        )
        return job.id

    def trigger_now(self, agent_key: str) -> None:
        _run_agent(agent_key)

    def list_schedules(self) -> list[dict]:
        result = []
        for job in self._scheduler.get_jobs():
            next_run = job.next_run_time.isoformat() if job.next_run_time else ""
            result.append(
                {
                    "agent_key": job.id,
                    "schedule": str(job.trigger),
                    "description": job.name,
                    "next_run": next_run,
                    "active": job.next_run_time is not None,
                }
            )
        return result

    def start(self) -> None:
        self._scheduler.start()

def _run_agent(agent_key: str) -> None:
    """Invoke office_manager.py run <agent_key> as a subprocess."""
    subprocess.run(
        [sys.executable, "office_manager.py", "run", agent_key],
        cwd=_PROJECT_ROOT,
        check=False,
    )
