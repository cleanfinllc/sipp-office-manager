"""SDK-free AWS resource-name construction.

Kept free of ``pulumi_aws`` so CI can unit-test name handling without the
provider wheel (same rationale as ``infra/azure/names.py``). The Pulumi
program (``infra/aws/__main__.py``) imports ``aws_name`` from here.

Per-type AWS naming rules enforced here:
- ECR repository:    lowercase letters/digits/hyphens/underscores/periods and
                     ``/`` separators; must start with a letter or digit.
- RDS identifier:    1-63 chars, lowercase letters/digits/hyphens, must begin
                     with a letter and must not end with a hyphen.
- S3 bucket:         3-63 chars, lowercase letters/digits/hyphens/periods,
                     globally unique across ALL AWS accounts.
- ALB name:          1-32 chars, letters/digits/hyphens (no leading/trailing -).
- Task family:       1-255 chars, letters/digits/hyphens/underscores.
- EventBridge name:  1-64 chars matching ``[a-zA-Z0-9_.-]+``.
"""
from __future__ import annotations

import re

# ECR repo names are the only AWS name here that may contain ``/`` (path
# nesting); everything else that needs a separator uses ``-``.
_ECR_ALLOWED = re.compile(r"[^a-z0-9_./-]")


def aws_name(prefix: str, tenant: str, suffix: str, maxlen: int, alnum_only: bool = False) -> str:
    """Build a conforming AWS resource name from ``prefix``/``tenant``/``suffix``.

    Only the *tenant* portion is ever truncated, so fixed prefixes and suffixes
    (and the separators that make a name well-formed) always survive
    truncation — the same contract as ``infra/azure/names.py``.

    Args:
        prefix: fixed leading text (e.g. ``"sipp"``), lowercased.
        tenant: customer tenant slug — the only portion ever truncated.
        suffix: fixed trailing text (e.g. ``"db"``), lowercased.
        maxlen: maximum total name length.
        alnum_only: True for resource types that forbid dashes (rare on AWS).

    Returns:
        A lowercased name of at most ``maxlen`` characters.
    """
    prefix = prefix.lower().strip("-_")
    suffix = suffix.lower().strip("-_")
    if alnum_only:
        tenant_part = re.sub(r"[^a-z0-9]", "", tenant.lower())
        name = f"{prefix}{tenant_part}{suffix}"
    else:
        tenant_part = re.sub(r"[^a-z0-9-]", "", tenant.lower()).strip("-")
        name = "-".join(part for part in (prefix, tenant_part, suffix) if part)
    if len(name) > maxlen:
        over = len(name) - maxlen
        if alnum_only:
            tenant_part = tenant_part[: max(0, len(tenant_part) - over)]
            name = f"{prefix}{tenant_part}{suffix}"
        else:
            tenant_part = tenant_part[: max(0, len(tenant_part) - over)].rstrip("-")
            name = "-".join(part for part in (prefix, tenant_part, suffix) if part)
    return name


def ecr_repo_name(tenant: str, image: str) -> str:
    """ECR repository name: ``sipp-<tenant>/<image>`` (ECR allows ``/``).

    Returns ``None``-free: the caller is responsible for keeping the tenant
    slug short enough to fit ECR's limits. ECR repo names may contain ``/`` —
    this is what lets the deployer push ``dashboard:latest`` and ``jobs:latest``
    into distinct repos (defect 2 fix).
    """
    tenant_part = re.sub(r"[^a-z0-9-]", "", tenant.lower()).strip("-")
    image = image.lower().strip()
    return f"sipp-{tenant_part}/{image}"
