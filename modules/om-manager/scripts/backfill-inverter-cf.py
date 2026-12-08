#!/usr/bin/env python3
"""backfill-inverter-cf.py — recover per-inverter CF history into inverter_cf_daily.

Task 4 of the daily-CF handover: backfill what can be recovered, with
provenance. Every backfilled row is stamped so reconstructed data can never be
mistaken for measured daily capture.

Sources:
  1. PowerTrack BinData v2 (per-inverter daily kWh -> CF) — the API's real
     retention window is probed first, never assumed.
  2. incident_tracker.fault_details snapshots ("CF=xx.x%", detected_at) —
     these exist ONLY where a fault fired, so they skew toward bad readings;
     the bias is recorded in docs/internal/DECISIONS.md.

Safeguards:
  - Dry-run is the default; nothing writes without --execute.
  - Only gaps are filled: INSERT ... ON CONFLICT DO NOTHING.
  - Backfilled rows carry status NULL (never a retroactive classification /
    dispatch ticket) and source = 'backfill_bindata' | 'backfill_incident'.
  - Dates before the recoverable window are genuinely gone — not manufactured.

Usage:
  python backfill-inverter-cf.py --probe
  python backfill-inverter-cf.py --incidents            # dry-run
  python backfill-inverter-cf.py --incidents --execute
  python backfill-inverter-cf.py --bindata --execute    # uses probed window
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent.parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(REPO_ROOT))

_parse_spec = importlib.util.spec_from_file_location(
    "parse_alsoenergy", SCRIPT_DIR / "1-parse-alsoEnergy.py")
_parse = importlib.util.module_from_spec(_parse_spec)
_parse_spec.loader.exec_module(_parse)

from db.connection import get_connection  # noqa: E402

CF_RE = re.compile(r"CF=\s*([0-9]+(?:\.[0-9]+)?)")


def _load_ae_credentials(config):
    username = os.environ.get("AE_USERNAME", "")
    password = os.environ.get("AE_PASSWORD", "")
    if username and password:
        return username, password
    creds_rel = config.get("ae_credentials_file", "credentials/ae-credentials.json")
    creds_path = REPO_ROOT / creds_rel
    if creds_path.exists():
        with open(creds_path, encoding="utf-8") as f:
            creds = json.load(f)
        return creds["username"], creds["password"]
    raise RuntimeError("AlsoEnergy credentials not found")


def _probe_retention(config, known_inverter_hw=None):
    """Probe BinData v2 BinDay retention across older offsets (no writes)."""
    from lib.ae_lib import get_token_sync, query_bindata, discover_inverters
    import aiohttp
    username, password = _load_ae_credentials(config)
    token = get_token_sync(username, password)

    async def _discover():
        async with aiohttp.ClientSession() as session:
            return await discover_inverters(session, token)

    invs = asyncio.run(_discover())
    if not invs:
        print("[probe] no inverters discovered — cannot probe")
        return None
    target = next((i for i in invs if i["siteId"] == 91008), invs[0])
    hw = known_inverter_hw or target["hardwareId"]
    inv = [{"hardwareId": hw, "siteId": target["siteId"],
            "ratedKw": target.get("ratedKw") or 62.0,
            "energyField": target.get("energyField") or "KwhAC"}]
    print(f"[probe] hardware {hw} site {target['siteId']} ({target.get('name', '')[:40]})")
    steps = [7, 30, 60, 90, 120, 150, 180, 240, 300, 365, 450, 540, 730]

    async def _has(probe_date):
        import aiohttp
        async with aiohttp.ClientSession() as session:
            try:
                res = await query_bindata(session, token, inv, probe_date,
                                          "America/Los_Angeles")
                return bool(res.get(hw) and res[hw].get("kWh") is not None)
            except Exception:
                return False

    async def _run():
        present = {}
        for offset in steps:
            probe = (date.today() - timedelta(days=offset)).isoformat()
            got = await _has(probe)
            present[probe] = got
            print(f"[probe] {probe} (d-{offset}): {'data' if got else 'no data'}")
        return present

    present = asyncio.run(_run())
    oldest = max((o for o in steps
                  if present.get((date.today() - timedelta(days=o)).isoformat())),
                 default=None)
    print(f"[probe] BinData v2 per-inverter retention floor: ~"
          f"{'unknown' if oldest is None else oldest} days")
    return oldest


def _incident_backfill(conn, execute=False):
    """Backfill CF from incident_tracker fault_details snapshots (gaps only)."""
    rows = conn.execute(
        "SELECT incident_id, ae_site_name, ae_inverter_name, inverter_id, "
        "fault_details, detected_at FROM incident_tracker "
        "WHERE fault_details ~ 'CF=[0-9]' ORDER BY detected_at"
    ).fetchall()
    matched = unmatched = existing_skip = 0
    for r in rows:
        m = CF_RE.search(r["fault_details"] or "")
        if not m:
            continue
        cf = float(m.group(1))
        try:
            report_date = datetime.fromisoformat(
                str(r["detected_at"]).replace("Z", "+00:00")).date().isoformat()
        except Exception:
            continue
        inv_id = r["inverter_id"]
        if inv_id is None:
            inv_id = _parse._find_registry_inverter(
                conn, r["ae_site_name"], r["ae_inverter_name"])
        if inv_id is None:
            unmatched += 1
            continue
        if execute:
            cur = conn.execute("""
                INSERT INTO inverter_cf_daily
                    (inverter_id, report_date, cf_pct, status, source,
                     ae_site_name, ae_inverter_name)
                VALUES (?,?,?,NULL,'backfill_incident',?,?)
                ON CONFLICT (inverter_id, report_date) DO NOTHING RETURNING id
            """, (inv_id, report_date, cf, r["ae_site_name"], r["ae_inverter_name"]))
            if cur.fetchone():
                matched += 1
            else:
                existing_skip += 1
        else:
            row = conn.execute(
                "SELECT 1 FROM inverter_cf_daily "
                "WHERE inverter_id=? AND report_date=?",
                (inv_id, report_date)).fetchone()
            if row is None:
                matched += 1
            else:
                existing_skip += 1
    print(f"[incidents] {len(rows)} snapshots: {matched} would insert, "
          f"{existing_skip} already present, {unmatched} no registry match")
    return matched


def _bindata_backfill(config, execute=False, max_days=30):
    """Backfill per-inverter daily CF from BinData v2 across the window."""
    from lib.ae_lib import get_token_sync, discover_inverters, SITE_NAMES
    import aiohttp
    from lib.ae_lib import CDT_SITES, PUERTO_RICO_SITES, query_bindata
    username, password = _load_ae_credentials(config)
    token = get_token_sync(username, password)

    async def _fetch_day(session, invs, day):
        out = {}
        for batch, tz in (
            ([i for i in invs if i["siteId"] not in (CDT_SITES | PUERTO_RICO_SITES)],
             "America/Los_Angeles"),
            ([i for i in invs if i["siteId"] in CDT_SITES], "America/Chicago"),
            ([i for i in invs if i["siteId"] in PUERTO_RICO_SITES],
             "America/Puerto_Rico"),
        ):
            if batch:
                out.update(await query_bindata(session, token, batch, day, tz))
        return out

    async def _run():
        async with aiohttp.ClientSession() as session:
            invs = await discover_inverters(session, token)
            by_site = {inv["hardwareId"]: (SITE_NAMES.get(inv["siteId"],
                                                          str(inv["siteId"])),
                                           inv.get("name", ""))
                       for inv in invs}
            total = 0
            for offset in range(1, max_days + 1):
                day = (date.today() - timedelta(days=offset)).isoformat()
                res = await _fetch_day(session, invs, day)
                if not res:
                    continue
                gaps = 0
                with get_connection("om") as conn:
                    for hw_id, val in res.items():
                        if val.get("kWh") is None:
                            continue
                        site, name = by_site.get(hw_id, ("", ""))
                        inv_id = _parse._find_registry_inverter(conn, site, name)
                        if inv_id is None:
                            continue
                        if execute:
                            # RETURNING id distinguishes a real insert from a
                            # DO NOTHING skip, same as the incident path — the
                            # execute-mode counter used to stay at 0 ("0 gaps
                            # (inserted)" on every day) while rows landed.
                            cur = conn.execute("""
                                INSERT INTO inverter_cf_daily
                                    (inverter_id, report_date, cf_pct, energy_kwh,
                                     status, source, ae_site_name, ae_inverter_name)
                                VALUES (?,?,?,?,NULL,'backfill_bindata',?,?)
                                ON CONFLICT (inverter_id, report_date) DO NOTHING
                                RETURNING id
                            """, (inv_id, day, val.get("cf"), val["kWh"], site, name))
                            if cur.fetchone():
                                gaps += 1
                        else:
                            row = conn.execute(
                                "SELECT 1 FROM inverter_cf_daily "
                                "WHERE inverter_id=? AND report_date=?",
                                (inv_id, day)).fetchone()
                            if row is None:
                                gaps += 1
                total += gaps
                print(f"  {day}: {len(res)} devices, {gaps} gaps "
                      f"({'would insert' if not execute else 'inserted'})")
            return total

    return asyncio.run(_run())


def main():
    from core.config_loader import module_config_path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true",
                        help="Probe BinData v2 retention window (no writes)")
    parser.add_argument("--bindata", action="store_true",
                        help="Backfill from BinData v2 (gaps only)")
    parser.add_argument("--incidents", action="store_true",
                        help="Backfill CF snapshots from incident_tracker")
    parser.add_argument("--max-days", type=int, default=30,
                        help="BinData backfill lookback in days (default 30)")
    parser.add_argument("--execute", action="store_true",
                        help="Write rows (default is dry-run)")
    args = parser.parse_args()

    with open(module_config_path("om-manager", "om-config.json"),
              encoding="utf-8") as f:
        config = json.load(f)

    if args.probe:
        _probe_retention(config)
        if not args.bindata and not args.incidents:
            return

    if args.bindata:
        print(f"[bindata] {'DRY RUN' if not args.execute else 'EXECUTE'} "
              f"lookback {args.max_days}d")
        _bindata_backfill(config, execute=args.execute, max_days=args.max_days)

    if args.incidents:
        print(f"[incidents] {'DRY RUN' if not args.execute else 'EXECUTE'}")
        with get_connection("om") as conn:
            _incident_backfill(conn, execute=args.execute)


if __name__ == "__main__":
    main()