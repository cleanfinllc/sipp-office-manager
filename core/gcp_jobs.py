"""Cloud Run job naming — the ONE definition, owned by the runtime.

`infra/gcp/gcp_joblist.py` (the Pulumi program's job list) imports these, so
the names Pulumi CREATES and the names the dashboard TRIGGERS cannot drift.

Why the rule lives here and not in infra/: `.dockerignore` excludes `infra/`
from every container image — it is deploy-time tooling. The dashboard's
launch endpoint resolves job names at runtime INSIDE the container, and the
first version of that resolver imported gcp_joblist directly: its unit tests
passed on the host, where the directory exists, and every production GUI
launch answered `No module named 'gcp_joblist'` (found 2026-08-17 by the
autonomous loop's first Loop-2 click). The import direction follows what
gcp_joblist already does with core.config_loader: core owns, infra reads.
"""
from __future__ import annotations

# Agents that RIDE another agent's Cloud Run job: their schedule fires the
# host job with an AGENT_MODULE containerOverride instead of owning a job.
SHARED_JOB: dict[str, str] = {
    "om_threads": "om_manager",
    "om_weekly":  "om_manager",
    # The case agent's mail poll is a 15-minute cadence on the same job/image;
    # giving it its own Cloud Run job would double the image and the DB pool.
    "om_case_agent": "om_manager",
}


def gcp_job_name(agent_key: str) -> str:
    """Cloud Run job name for an agent (its host agent's, when shared)."""
    host = SHARED_JOB.get(agent_key, agent_key)
    return f"sipp-{host.lower().replace('_', '-')}"
