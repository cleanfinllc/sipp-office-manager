"""Launch policy — determines how and when to launch Cloud Run jobs for Phase 1.

Phase 1 launches each agent from the GUI via the dashboard's /api/jobs/trigger endpoint,
or directly via gcloud run jobs execute.

The prompt specifies: "orchestrator drives Playwright directly" for GUI-based launching,
with a fallback to gcloud CLI for non-GUI agents.
"""

from __future__ import annotations

import json
import structlog
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = structlog.get_logger(__name__)

ROOT = Path(__file__).resolve().parents[3]

# Agents that are launched from the GUI (dashboard trigger) vs gcloud
GUI_LAUNCHED_AGENTS = {
    "infra_check", "meter_trueup", "dscr_monitor", "rec_tracker",
    "tax_equity", "reserve_manager", "debt_register", "sale_leaseback",
    "pm_scheduler", "contract_ledger", "market_feed",
}

CLOUD_RUN_AGENTS = {
    "warehouse", "rag_index", "om_threads", "lender_packager",
    "entity_calendar", "storage_monitor", "bess_sizing", "bank_downloader",
}


@dataclass
class LaunchResult:
    """Result of launching a Cloud Run job."""

    success: bool
    job_name: str
    execution_id: str = ""
    error: str = ""


def launch_via_gui(
    agent_key: str,
    dashboard_url: str,
    token: str,
    flags: dict[str, Any] | None = None,
) -> LaunchResult:
    """Launch an agent via the dashboard /api/jobs/trigger endpoint.

    Uses the IAP token for authorization. Returns the execution result.
    """
    import urllib.request
    import urllib.error

    url = f"{dashboard_url}/api/jobs/trigger"
    body = json.dumps({"agent_key": agent_key, "flags": flags or {}}).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode())
            execution_id = data.get("execution_id", data.get("run_id", ""))
            return LaunchResult(
                success=True,
                job_name=agent_key,
                execution_id=str(execution_id),
            )
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        logger.error("GUI launch failed", agent=agent_key, status=exc.code, detail=detail)
        return LaunchResult(
            success=False,
            job_name=agent_key,
            error=f"HTTP {exc.code}: {detail}",
        )
    except Exception as exc:
        logger.error("GUI launch error", agent=agent_key, error=str(exc))
        return LaunchResult(
            success=False,
            job_name=agent_key,
            error=str(exc),
        )


def launch_via_gcloud(
    agent_key: str,
    stack: str | None = None,
    args: list[str] | None = None,
) -> LaunchResult:
    """Launch a Cloud Run job directly via gcloud CLI.

    Used for agents that are not GUI-triggered (e.g. warehouse, rag_index).
    """
    job_name = f"sipp-{agent_key}"
    cmd = [
        "gcloud", "run", "jobs", "execute", job_name,
        "--region", "us-central1",
        "--format=json",
        "--wait",
    ]
    if args:
        cmd += ["--args", *args]

    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=600,
        )
        if r.returncode != 0:
            return LaunchResult(
                success=False,
                job_name=job_name,
                error=r.stderr[-500:],
            )
        try:
            data = json.loads(r.stdout)
            execution_id = data.get("metadata", {}).get("name", "")
        except (json.JSONDecodeError, AttributeError):
            execution_id = ""
        return LaunchResult(
            success=True,
            job_name=job_name,
            execution_id=execution_id,
        )
    except subprocess.TimeoutExpired:
        return LaunchResult(
            success=False,
            job_name=job_name,
            error="gcloud job execute timed out (600s)",
        )
    except Exception as exc:
        return LaunchResult(
            success=False,
            job_name=job_name,
            error=str(exc),
        )


def launch_agent(
    agent_key: str,
    ctx,
    flags: dict[str, Any] | None = None,
) -> LaunchResult:
    """Launch an agent, choosing GUI or gcloud based on the agent key."""
    if agent_key in GUI_LAUNCHED_AGENTS:
        return launch_via_gui(
            agent_key=agent_key,
            dashboard_url=ctx.stack_url,
            token=ctx.token,
            flags=flags,
        )
    else:
        return launch_via_gcloud(
            agent_key=agent_key,
            stack=ctx.stack,
        )