"""Deployment ladder — build, test, promote, and auto-rollback.

Implements the three-rung verification ladder (reusing logic from
``tests/autonomous/tools/verify.py``) PLUS autonomous post-promote health
watching and automatic rollback.

Rungs:
  L1 — local Docker stack rebuild + repro
  L2 — ``--no-traffic`` tagged revision on Cloud Run (startup-log scan)
  Gate — verify the revision before promoting
  L3 — promote to live traffic
  Watch — post-promote health monitoring with automatic rollback
  Halt — if a second consecutive rollback fires, halt the session

The prompt's §6 says: "an autonomous promoter must be able to un-promote,
so §6 adds a post-promote health watch and automatic rollback, which do not
exist today."
"""

from __future__ import annotations

import json
import structlog
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

logger = structlog.get_logger(__name__)

ROOT = Path(__file__).resolve().parents[3]
SERVICE = "sipp-dashboard"

# Health watch constants
HEALTH_CHECK_INTERVAL = 10  # seconds between health checks
HEALTH_CHECK_MAX_RETRIES = 12  # 2 minutes of health checks
HEALTH_CHECK_PATH = "/health"


@dataclass
class LadderResult:
    """Result of one rung on the deployment ladder."""

    rung: str  # "L1" | "L2" | "L3" | "watch" | "rollback"
    success: bool = False
    revision: str = ""
    deploy_id: str = ""
    error: str = ""
    rollback_revision: str = ""
    health_check_results: list[dict] = field(default_factory=list)


@dataclass
class LadderState:
    """Persistent state across ladder rungs for the same promotion cycle."""

    promoted_revision: str = ""
    pre_promote_revision: str = ""
    rollback_count: int = 0
    max_rollbacks: int = 1  # Halt after this many consecutive rollbacks
# ── L0 & L1 ──────────────────────────────────────────────────────────────────


def local_build() -> bool:
    """L0 — Build the local Docker image. Returns True on success."""
    logger.info("L0: Building local Docker image...")
    try:
        r = subprocess.run(
            ["bash", str(ROOT / "scripts" / "local-deploy.sh"), "build"],
            cwd=ROOT, capture_output=True, text=True, timeout=900,
        )
        if r.returncode != 0:
            logger.error("L0 build failed", stderr=r.stderr[-500:])
            return False
        logger.info("L0 build OK")
        return True
    except subprocess.TimeoutExpired:
        logger.error("L0 build timed out (900s)")
        return False
    except Exception as exc:
        logger.error("L0 build error", error=str(exc))
        return False


def l1_local_dashboard(repro_cmd: str | None = None) -> LadderResult:
    """L1 — Redeploy local Docker stack and optionally run a repro command."""
    logger.info("L1: Starting local Docker stack...")
    try:
        r = subprocess.run(
            ["bash", str(ROOT / "scripts" / "local-deploy.sh"), "start"],
            cwd=ROOT, capture_output=True, text=True, timeout=900,
        )
        if r.returncode != 0:
            return LadderResult(
                rung="L1", success=False,
                error=f"local-deploy.sh start exited {r.returncode}: {r.stderr[-300:]}",
            )
    except subprocess.TimeoutExpired:
        return LadderResult(rung="L1", success=False, error="local-deploy timed out (900s)")
    except Exception as exc:
        return LadderResult(rung="L1", success=False, error=str(exc))

    if repro_cmd:
        logger.info("L1: Running repro command...")
        try:
            r = subprocess.run(repro_cmd, shell=True, cwd=ROOT,
                               capture_output=True, text=True, timeout=1800)
            if r.returncode != 0:
                return LadderResult(
                    rung="L1", success=False,
                    error=f"Repro exited {r.returncode}: {r.stderr[-300:]}",
                )
        except subprocess.TimeoutExpired:
            return LadderResult(rung="L1", success=False, error="Repro timed out (1800s)")
        except Exception as exc:
            return LadderResult(rung="L1", success=False, error=str(exc))

    return LadderResult(rung="L1", success=True)
# ── L2 & Gate ───────────────────────────────────────────────────────────────


def l2_tagged_revision(
    image: str,
    tag_num: int,
    region: str = "us-central1",
) -> LadderResult:
    """L2 — Deploy a --no-traffic tagged revision.

    The tag→revision resolution and the Ready parse live in
    ``tests/autonomous/tools/verify.py`` — this module used to carry its own
    copies with BOTH of the bugs verify.py fixed (polling ``<service>-<tag>``,
    a revision name that never exists, and reading ``conditions[0]`` rather
    than the type=Ready entry), so every ladder deploy reported "not Ready".
    Same one-definition rule as ``core/inverter_names.py`` / ``core/gcp_jobs.py``.
    """
    from tests.cloud_auth import PROJECT_ID
    from tests.autonomous.tools.verify import (
        resolve_tagged_revision,
        wait_revision_ready,
    )

    tag = f"agentfix-{tag_num}"
    logger.info("L2: Deploying no-traffic revision", tag=tag, image=image[:40])

    try:
        r = subprocess.run([
            "gcloud", "run", "deploy", SERVICE, "--image", image,
            "--no-traffic", "--tag", tag, "--region", region,
            "--project", PROJECT_ID, "--quiet",
        ], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return LadderResult(
                rung="L2", success=False,
                error=f"gcloud run deploy exited {r.returncode}: {r.stderr[-500:]}",
            )
        revision = resolve_tagged_revision(tag)
        if not revision:
            return LadderResult(
                rung="L2", success=False,
                error=f"could not resolve the {tag} revision from status.traffic",
            )
        if wait_revision_ready(revision, attempts=24):
            return LadderResult(rung="L2", success=True, revision=revision)
        return LadderResult(
            rung="L2", success=False,
            error=f"Revision {revision} (tag {tag}) not Ready within 2 min",
        )
    except subprocess.TimeoutExpired:
        return LadderResult(rung="L2", success=False, error="gcloud deploy timed out")
    except Exception as exc:
        return LadderResult(rung="L2", success=False, error=str(exc))


def gate_pre_promote_check(revision: str) -> bool:
    """Gate — verify revision is healthy before promoting."""
    from tests.autonomous.tools.verify import revision_ready_status
    try:
        return revision_ready_status(revision) == "True"
    except Exception:
        return False
# ── L3 & Watch ──────────────────────────────────────────────────────────────


def l3_promote(region: str = "us-central1") -> LadderResult:
    """L3 — Switch live traffic to the latest revision."""
    from tests.cloud_auth import PROJECT_ID

    try:
        r = subprocess.run([
            "gcloud", "run", "services", "describe", SERVICE,
            "--region", region, "--project", PROJECT_ID,
            "--format=value(status.traffic[0].revision)",
        ], capture_output=True, text=True, timeout=60)
        pre_promote_revision = r.stdout.strip()
    except Exception:
        pre_promote_revision = ""

    logger.info("L3: Promoting to latest", pre_promote_revision=pre_promote_revision or "(unknown)")
    try:
        r = subprocess.run([
            "gcloud", "run", "services", "update-traffic", SERVICE,
            "--to-latest", "--region", region,
            "--project", PROJECT_ID, "--quiet",
        ], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return LadderResult(
                rung="L3", success=False,
                error=f"update-traffic exited {r.returncode}: {r.stderr[-500:]}",
            )
        return LadderResult(rung="L3", success=True, rollback_revision=pre_promote_revision)
    except subprocess.TimeoutExpired:
        return LadderResult(rung="L3", success=False, error="Promote timed out")
    except Exception as exc:
        return LadderResult(rung="L3", success=False, error=str(exc))


def watch_post_promote(timeout_seconds: int = 120) -> LadderResult:
    """Watch — monitor /health after promote for regression."""
    import requests
    from tests.cloud_auth import dashboard_url, identity_token

    url = f"{dashboard_url()}{HEALTH_CHECK_PATH}"
    result = LadderResult(rung="watch", success=True)
    deadline = time.time() + timeout_seconds
    token = identity_token()
    headers = {"Authorization": f"Bearer {token}"}

    while time.time() < deadline:
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            check = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status_code": resp.status_code,
                "body": resp.text[:200],
            }
            result.health_check_results.append(check)
            if resp.status_code == 200:
                try:
                    body = resp.json()
                    if body.get("status") == "ok":
                        return result
                except (json.JSONDecodeError, AttributeError):
                    pass
            result.success = False
        except requests.RequestException as exc:
            result.success = False
        time.sleep(HEALTH_CHECK_INTERVAL)

    result.success = False
    return result
# ── Rollback & Full ladder ──────────────────────────────────────────────────


def auto_rollback(revision: str, region: str = "us-central1") -> LadderResult:
    """Rollback — pin traffic to the previous known-good revision."""
    from tests.cloud_auth import PROJECT_ID
    if not revision:
        return LadderResult(rung="rollback", success=False, error="No rollback revision")
    try:
        r = subprocess.run([
            "gcloud", "run", "services", "update-traffic", SERVICE,
            "--to-revisions", f"{revision}=100",
            "--region", region, "--project", PROJECT_ID, "--quiet",
        ], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            return LadderResult(
                rung="rollback", success=False,
                error=f"Rollback exited {r.returncode}: {r.stderr[-500:]}",
            )
        return LadderResult(rung="rollback", success=True, revision=revision)
    except subprocess.TimeoutExpired:
        return LadderResult(rung="rollback", success=False, error="Rollback timed out")
    except Exception as exc:
        return LadderResult(rung="rollback", success=False, error=str(exc))


def full_ladder(
    image: str,
    tag_num: int,
    state: LadderState,
    repro_cmd: str | None = None,
) -> tuple[bool, LadderResult]:
    """Run the full deployment ladder: L1 -> L2 -> gate -> L3 -> watch -> auto-rollback."""
    if not local_build():
        return False, LadderResult(rung="L1", success=False, error="Local build failed")

    l1_result = l1_local_dashboard(repro_cmd)
    if not l1_result.success:
        return False, l1_result

    l2_result = l2_tagged_revision(image, tag_num)
    if not l2_result.success:
        return False, l2_result

    if not gate_pre_promote_check(l2_result.revision):
        return False, LadderResult(
            rung="gate", success=False, error=f"Gate failed for {l2_result.revision}",
        )

    l3_result = l3_promote()
    if l3_result.success:
        state.pre_promote_revision = l3_result.rollback_revision
        state.promoted_revision = l2_result.revision

        watch_result = watch_post_promote()
        if not watch_result.success:
            state.rollback_count += 1
            auto_rollback(state.pre_promote_revision)

            if state.rollback_count >= state.max_rollbacks:
                return False, LadderResult(
                    rung="halt", success=False,
                    error=f"Max rollbacks ({state.max_rollbacks}) exceeded — halted",
                )
            return False, watch_result

    return l3_result.success, l3_result