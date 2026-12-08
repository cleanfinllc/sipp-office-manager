"""Vendor → O&M cost type, from tenant config (``om-config.json`` paths.vendor_type_map).

The QBO cost fetcher, the invoice scanner and the DB setup each carried their
own hardcoded lists of this tenant's vendor names ("which vendor is preventive
maintenance", "which vendors does QBO already cover"). The same facts were
already in ``vendor_type_map``; three copies of them in code put vendor names
in the tracked tree and could drift from the config. This is the one reader.

``vendor_type_map`` maps a lower-case vendor-name FRAGMENT to a cost type, in
priority order (first match wins).
"""
from __future__ import annotations

# Cost types whose costs come from QuickBooks Online (fetch-qbo-costs.py), so a
# PDF invoice from one of those vendors would double-count. Category names,
# not vendor names — they are the same for every tenant.
QBO_SOURCED_COST_TYPES = ("Preventative Maintenance", "Insurance", "Accounting / Admin")


def _type_map(config: dict | None) -> dict[str, str]:
    paths = (config or {}).get("paths") or {}
    raw = paths.get("vendor_type_map") or {}
    return {str(k).lower(): str(v) for k, v in raw.items() if not str(k).startswith("_")}


def vendor_keywords(config: dict | None, cost_type: str) -> list[str]:
    """Every vendor fragment the tenant maps to ``cost_type``, in config order."""
    return [frag for frag, ct in _type_map(config).items() if ct == cost_type]


def qbo_covered_vendors(config: dict | None) -> list[str]:
    """Vendor fragments whose costs QBO supplies (skip their PDF invoices)."""
    return [frag for frag, ct in _type_map(config).items() if ct in QBO_SOURCED_COST_TYPES]


def cost_type_for_vendor(config: dict | None, vendor_name: str) -> str | None:
    """The configured cost type for a vendor name, or None."""
    lower = (vendor_name or "").lower()
    for frag, cost_type in _type_map(config).items():
        if frag and frag in lower:
            return cost_type
    return None
