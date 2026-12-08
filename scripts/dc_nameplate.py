#!/usr/bin/env python3
"""DC nameplate (kW) per AlsoEnergy PowerTrack site.

DC nameplate is **not** a single stored field in PowerTrack. ``get_site`` exposes
``productionData.systemSizeKw``, but that is the *AC* nameplate (sum of inverter AC
ratings) — not DC. DC nameplate must be computed from the per-inverter array config
returned by ``get_site_hardware(siteId, includeDeviceConfig=True)``:

    dc_watts(array) = stringCount * modulesPerString * wattsPerModule
    dc_nameplate_kw(site) = sum(dc_watts for every inverterConfig entry
                                across every deviceType == "Inverter" device) / 1000

Inverter devices are identified by ``config.deviceType == "Inverter"`` (equivalently
``functionCode == "PV"``). A single inverter may carry several ``inverterConfig``
entries (multiple MPPT/array groups) — all are summed.

The 27-site portfolio snapshot was produced by walking the PowerTrack MCP server
(``get_sites`` → ``get_site_hardware`` per site) on 2026-06-20 and persisted to
``dc_nameplate_by_site.json`` next to the repo root. Re-running this module prints
the summary table from that snapshot; ``compute_dc_nameplate_kw`` is exposed so the
same math can be applied to a fresh ``get_site_hardware`` response.

Cross-logger note: sites 91016 (Oak Ridge HS) and 91023 (Cedar Falls HS) share
data loggers/meters, so each site's ``get_site_hardware`` response carries the
partner site's meter. Inverters are still attributed correctly because their
``stringId`` (``..._S<siteId>_PV#``) encodes the owning site — we sum only the
inverter devices, never the meter.
"""

from __future__ import annotations

import json
from pathlib import Path

SNAPSHOT_PATH = Path(__file__).resolve().parent.parent / "dc_nameplate_by_site.json"


def compute_dc_nameplate_kw(hardware_response: dict) -> float | None:
    """Sum DC nameplate (kW) from a ``get_site_hardware`` response.

    Returns ``None`` when no configured inverter array data is present (meter-only
    site, unconfigured inverter, or a computed total of 0) — these are treated as
    "missing/unconfigured" rather than zero capacity.
    """
    total_dc_watts = 0
    for device in hardware_response.get("hardware", []):
        config = device.get("config", {})
        if config.get("deviceType") != "Inverter":
            continue
        for inv_cfg in config.get("inverterConfig", []):
            strings = inv_cfg.get("stringCount", 0)
            modules = inv_cfg.get("modulesPerString", 0)
            watts = inv_cfg.get("wattsPerModule", 0)
            total_dc_watts += strings * modules * watts
    return round(total_dc_watts / 1000, 3) if total_dc_watts > 0 else None


def count_inverters(hardware_response: dict) -> int:
    """Number of Inverter devices in a ``get_site_hardware`` response."""
    return sum(
        1
        for device in hardware_response.get("hardware", [])
        if device.get("config", {}).get("deviceType") == "Inverter"
    )


def print_summary(rows: list[dict]) -> None:
    """Print the site_id | site_name | DC nameplate table + portfolio footer."""
    print(f"{'Site ID':<8} | {'Site Name':<46} | {'DC Nameplate (kW)':>17}")
    print(f"{'-' * 8}-|-{'-' * 46}-|-{'-' * 17}")
    with_dc = 0
    total_dc = 0.0
    for row in rows:
        dc = row.get("dc_nameplate_kw")
        dc_str = f"{dc:,.3f}".rstrip("0").rstrip(".") if dc is not None else "—"
        print(f"{row['site_id']:<8} | {row['site_name']:<46.46} | {dc_str:>17}")
        if dc:
            with_dc += 1
            total_dc += dc
    missing = len(rows) - with_dc
    print()
    print(
        f"Total sites: {len(rows)} | With DC nameplate: {with_dc} | "
        f"Missing/unconfigured: {missing} | "
        f"Total portfolio DC (kW): {total_dc:,.3f}"
    )


def main() -> None:
    rows = json.loads(SNAPSHOT_PATH.read_text())
    print_summary(rows)


if __name__ == "__main__":
    main()
