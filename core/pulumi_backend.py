"""Which Pulumi state backend a deployment uses — pinned per project, never ambient.

The Pulumi CLI keeps ONE global "current" backend in ~/.pulumi/credentials.json,
set by whichever project last ran `pulumi login`. This repo never logged in
itself, so a `pulumi login gs://another-project-pulumi-state` from another
project on the same workstation (2026-10-26) silently re-pointed every sipp
deploy at that project's bucket: ``deploy.py --action up`` died with a 403 on a
bucket this deployment has no business reading, and nothing in the repo said why.

A deployment therefore names its backend explicitly. Resolution order:
  1. $PULUMI_BACKEND_URL, if the operator set it (explicit wins);
  2. ``pulumi_backend_url`` in config/tenant.json;
  3. GCP only: ``gs://sipp-pulumi-state-<gcp_project_id>`` — the bucket the stack
     was created in (verified for the ``acme`` tenant). AWS/Azure return None and
     keep their existing behaviour.

The result is exported as PULUMI_BACKEND_URL, which the CLI honours for every
command and which child processes inherit, so ``pulumi`` run by deploy.py,
cloud-deploy.sh and the preflight all agree and no global login is touched.
"""
from __future__ import annotations

import os
from typing import MutableMapping, Optional

STATE_BUCKET_PREFIX = "sipp-pulumi-state-"


def backend_url(cloud: str, environ: Optional[MutableMapping[str, str]] = None) -> Optional[str]:
    """The backend URL this deployment should use, or None to leave Pulumi's default."""
    env = os.environ if environ is None else environ
    explicit = (env.get("PULUMI_BACKEND_URL") or "").strip()
    if explicit:
        return explicit
    if cloud != "gcp":
        return None
    from core.config_loader import get_config
    tenant = get_config("tenant") or {}
    configured = (tenant.get("pulumi_backend_url") or "").strip()
    if configured:
        return configured
    project = (tenant.get("gcp_project_id") or "").strip()
    return f"gs://{STATE_BUCKET_PREFIX}{project}" if project else None


def pin_backend(cloud: str, environ: Optional[MutableMapping[str, str]] = None) -> Optional[str]:
    """Export the resolved backend as PULUMI_BACKEND_URL. Returns it (or None)."""
    env = os.environ if environ is None else environ
    url = backend_url(cloud, env)
    if url:
        env["PULUMI_BACKEND_URL"] = url
    return url


if __name__ == "__main__":  # used by scripts/cloud-deploy.sh
    import sys
    print(backend_url(sys.argv[1] if len(sys.argv) > 1 else "gcp") or "")
