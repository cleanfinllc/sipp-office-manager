#!/usr/bin/env python3
"""
test-cf-api.py — Integration test for the AlsoEnergy API CF pathway.

Fetches hourly CF data from the AlsoEnergy REST API for a target date,
computes cf_daily_summary aggregates, and prints a validation report.
Does NOT write to the database unless --write is specified.

Usage:
    python modules/om-manager/scripts/test-cf-api.py
    python modules/om-manager/scripts/test-cf-api.py --date 2026-05-19
    python modules/om-manager/scripts/test-cf-api.py --date 2026-05-19 --write
    python modules/om-manager/scripts/test-cf-api.py --date 2026-05-19 --fallback
    python modules/om-manager/scripts/test-cf-api.py --date 2026-05-19 --debug
"""

import asyncio
import argparse
import json
import os
import sys
from datetime import datetime, timedelta

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, PROJECT_ROOT)

from core.config_loader import module_config_path
from lib.ae_lib import fetch_hourly_cf
from lib.cf_report_lib import compute_cf_daily_summary

def load_config():
    with open(module_config_path("om-manager", "om-config.json"), encoding="utf-8") as f:
        return json.load(f)

def load_credentials(config):
    username = os.environ.get("AE_USERNAME", "")
    password = os.environ.get("AE_PASSWORD", "")
    if username and password:
        return username, password
    creds_rel = config.get("ae_credentials_file", "credentials/ae-credentials.json")
    creds_path = os.path.join(REPO_ROOT, creds_rel)
    if not os.path.exists(creds_path):
        raise FileNotFoundError(
            f"Credentials file not found: {creds_path}\n"
            "Create it with: {\"username\": \"...\", \"password\": \"...\"}\n"
            "Or set AE_USERNAME / AE_PASSWORD environment variables."
        )
    with open(creds_path, encoding="utf-8") as f:
        creds = json.load(f)
    if creds.get("password") == "<ae-password-here>":
        raise ValueError(
            f"Credentials file {creds_path} still has placeholder password.\n"
            "Edit the file and set the real AlsoEnergy password."
        )
    return creds["username"], creds["password"]

def print_report(site_data: dict, target_date: str, elapsed: float, n_inverters: int):
    print(f"\n{'='*78}")
    print(f"  CF DAILY SUMMARY — {target_date}  ({elapsed:.1f}s, {n_inverters} inverters)")
    print(f"{'='*78}")
    print(f"  {'Site':<40} {'Sun Hrs':>7} {'Avg CF%':>7} {'Max CF%':>7} {'Min CF%':>7} {'Inv':>4}")
    print(f"  {'-'*40} {'-'*7} {'-'*7} {'-'*7} {'-'*7} {'-'*4}")
    for site_name in sorted(site_data):
        d = site_data[site_name]
        print(f"  {site_name:<40} {d['sun_hours']:>7.1f} {d['avg_cf_pct']:>7.1f} "
              f"{d['max_cf_pct']:>7.1f} {d['min_cf_pct']:>7.1f} {d['inverter_count']:>4}")
    print(f"{'='*78}")
    print(f"  Total sites: {len(site_data)}")

def validate(site_data: dict) -> list[str]:
    issues = []
    if len(site_data) == 0:
        issues.append("ERROR: No sites returned — API may have failed")
        return issues
    if len(site_data) < 20:
        issues.append(f"WARNING: Only {len(site_data)} sites returned (expected ~27)")

    for site, d in site_data.items():
        if not (0 < d["sun_hours"] <= 24):
            issues.append(f"WARNING: {site}: sun_hours={d['sun_hours']:.1f} (expected 1–24)")
        if not (0 <= d["avg_cf_pct"] <= 100):
            issues.append(f"WARNING: {site}: avg_cf_pct={d['avg_cf_pct']:.1f} out of range")
        if d["inverter_count"] == 0:
            issues.append(f"WARNING: {site}: inverter_count=0")

    return issues

def write_to_db(site_data: dict, target_date: str, threshold: float):
    from db.connection import get_connection
    conn = get_connection("om")
    inserted = 0
    for site_name, data in site_data.items():
        conn.execute("""
            INSERT INTO cf_daily_summary
                (ae_site_name, report_date, avg_cf_pct, max_cf_pct, min_cf_pct,
                 sun_hours, inverter_count, source_file)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(ae_site_name, report_date) DO UPDATE SET
                avg_cf_pct    = excluded.avg_cf_pct,
                max_cf_pct    = excluded.max_cf_pct,
                min_cf_pct    = excluded.min_cf_pct,
                sun_hours     = excluded.sun_hours,
                inverter_count = excluded.inverter_count,
                source_file   = excluded.source_file
        """, (site_name, target_date,
              data["avg_cf_pct"], data["max_cf_pct"], data["min_cf_pct"],
              data["sun_hours"], data["inverter_count"],
              f"api:{target_date}"))
        inserted += 1
    conn.commit()
    conn.close()
    print(f"\n[WRITE] {inserted} sites written to cf_daily_summary for {target_date}")

def main():
    parser = argparse.ArgumentParser(description="Test AlsoEnergy API CF pathway")
    parser.add_argument("--date", default=None,
                        help="Target date YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--write", action="store_true",
                        help="Write results to cf_daily_summary (default: dry-run)")
    parser.add_argument("--fallback", action="store_true",
                        help="Skip C512, use BinData v2 directly")
    parser.add_argument("--debug", action="store_true",
                        help="Print raw API responses")
    args = parser.parse_args()

    target_date = args.date or (datetime.now().date() - timedelta(days=1)).strftime("%Y-%m-%d")

    print(f"\nAlsoEnergy CF API Test — {target_date}")
    print(f"  Mode: {'WRITE to DB' if args.write else 'DRY RUN (no DB writes)'}")
    print(f"  Method: {'BinData v2 only (--fallback)' if args.fallback else 'C512 -> BinData v2 fallback'}")
    print()

    config = load_config()
    threshold = config["thresholds"]["sun_hours_productive_cf_threshold_pct"]

    try:
        username, password = load_credentials(config)
        print(f"  Credentials: {username}")
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"\nERROR: {exc}")
        sys.exit(1)

    print()
    try:
        inverters, hourly_cf, elapsed = asyncio.run(
            fetch_hourly_cf(target_date, username, password, debug=args.debug)
        )
    except Exception as exc:
        print(f"\nERROR: API fetch failed: {exc}")
        sys.exit(1)

    if not hourly_cf:
        print("\nERROR: No hourly CF data returned from API")
        sys.exit(1)

    site_data = compute_cf_daily_summary(inverters, hourly_cf, target_date, threshold)

    print_report(site_data, target_date, elapsed, len(inverters))

    issues = validate(site_data)
    if issues:
        print("\nValidation issues:")
        for issue in issues:
            print(f"  {issue}")
    else:
        print(f"\n[OK] Validation passed — {len(site_data)} sites, all values in expected ranges")

    if args.write:
        write_to_db(site_data, target_date, threshold)
    else:
        print("\n[DRY RUN] Use --write to persist to cf_daily_summary")

if __name__ == "__main__":
    main()
