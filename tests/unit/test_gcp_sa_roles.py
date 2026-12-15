"""The runner SA's roles must be DECLARED, not remembered.

F-9 (2026-08-17, Loop 2): GUI launches that send containerOverrides — every
flagged agent, every dry_run checkbox, and om_weekly/om_threads which always
override AGENT_MODULE — returned 403 `run.jobs.runWithOverrides denied`.
`roles/run.developer` does not include that permission, and had itself been
granted OUT-OF-BAND: the Pulumi program declared only five roles, none of
which carries run.jobs.run, so a from-scratch `pulumi up` would produce a
deployment where the Launch button cannot trigger anything at all.

Both launch-path roles are now declared in the program. This test reads the
program source (the same style as the DASHBOARD_URL/IAP_CLIENT_ID pins) so
the grant cannot silently regress to tribal knowledge.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = (ROOT / "infra" / "gcp" / "__main__.py").read_text(encoding="utf-8")


def test_runner_sa_can_run_jobs():
    """run.invoker carries run.jobs.run — the plain-launch permission.

    NOT run.developer: the live project's IAM showed that role bound only to
    DELETED sipp-runner incarnations (the SA was deleted and recreated twice;
    the dead uids also solved the mystery Workspace DWD entry). The live SA
    never held it and plain runs worked regardless, so declaring it would
    have granted service/job write access the launch path does not need.
    """
    assert '"roles/run.invoker"' in SRC, (
        "the program does not grant run.invoker — plain job launches "
        "(run.jobs.run) have no declared permission"
    )
    assert '"roles/run.developer"' not in SRC, (
        "run.developer grants write access the launch path does not need — "
        "run.invoker + run.jobsExecutorWithOverrides are sufficient and least-"
        "privilege"
    )


def test_runner_sa_can_run_jobs_with_overrides():
    assert '"roles/run.jobsExecutorWithOverrides"' in SRC, (
        "run.jobs.runWithOverrides is not granted — every GUI launch that "
        "carries flags (and om_weekly/om_threads always) 403s (F-9)"
    )
