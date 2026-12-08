"""SDK-free Azure resource-name construction.

Kept free of ``pulumi_azure_native`` so CI can unit-test name handling without
the large wheel (same rationale as ``infra/azure/joblist.py``). The Pulumi
program (``infra/azure/__main__.py``) imports ``azure_name`` from here.

Per-type Azure naming rules enforced here:
- ACR registry:     5-50 chars, lowercase alphanumeric only (dashes are invalid).
- Key Vault:        3-24 chars, lowercase letters/digits/dashes, must not start
                     or end with a dash.
- Storage account:  3-24 chars, lowercase alphanumeric only.
- Flexible Server:  3-63 chars, lowercase letters/digits/hyphens, must not end
                     with a hyphen.
"""
from __future__ import annotations

import re


def azure_name(prefix: str, tenant: str, suffix: str, maxlen: int, alnum_only: bool = False) -> str:
    """Build a conforming Azure resource name from ``prefix``/``tenant``/``suffix``.

    Only the *tenant* portion is ever truncated, so fixed prefixes and suffixes
    (and the separators that make a Key Vault name well-formed) always survive
    truncation. The previous code sliced the whole string
    (``f"sipp-{tenant_id}-kv"[:24]``), which could amputate the suffix (a
    storage account losing its ``st``) or emit a Key Vault name ending in ``-``
    (both rejected by Azure). The tenant is lowercased, characters invalid for
    the target resource type are stripped, and leading/trailing separators are
    removed.

    Args:
        prefix: fixed leading text (e.g. ``"sipp"``), lowercased.
        tenant: customer tenant slug — the only portion ever truncated.
        suffix: fixed trailing text (e.g. ``"kv"``), lowercased.
        maxlen: maximum total name length.
        alnum_only: True for resource types that forbid dashes (ACR, storage).

    Returns:
        A lowercased name of at most ``maxlen`` characters.
    """
    prefix = prefix.lower().strip("-")
    suffix = suffix.lower().strip("-")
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
