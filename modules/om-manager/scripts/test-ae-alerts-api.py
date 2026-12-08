#!/usr/bin/env python3
"""
test-ae-alerts-api.py — Integration test for the AlsoEnergy Alerts API pathway.

Fetches all open alerts across the full 27-site portfolio and displays them as
a structured table, sorted by severity and duration. Does NOT write to the
database unless --write is specified.

Usage:
    python modules/om-manager/scripts/test-ae-alerts-api.py
    python modules/om-manager/scripts/test-ae-alerts-api.py --csv open_alerts.csv
    python modules/om-manager/scripts/test-ae-alerts-api.py --write
    python modules/om-manager/scripts/test-ae-alerts-api.py --debug
"""

import asyncio
import argparse
import json
import os
import sys
from datetime import datetime, timezone

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT    = os.path.dirname(os.path.dirname(PROJECT_ROOT))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)
sys.path.insert(0, PROJECT_ROOT)

from core.config_loader import module_config_path
from lib.ae_lib import fetch_open_alerts

DISPLAY_COLS = [
    "site_id",
    "site_name",
    "alert_id",
    "alert_code",
    "alert_description",
    "device_id",
    "device_description",
    "fired_at",
    "duration_hrs",
    "acknowledged",
    "alert_impact",
]

ALERT_CODE_NOTES = {
    418: "SMA Inverter Fault — Critical (AFCI arc risk; do NOT reset without locating fault source)",
    491: "SolarEdge Inverter Fault — Critical (RCD/isolation; megger DC strings)",
    614: "Rule Tool — Variable (energy ratio, uptime, temp, comms; check context for false positives)",
}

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

def print_report(alerts: list[dict], elapsed: float):
    from tabulate import tabulate

    if not alerts:
        print("\n✅  No open alerts found across the portfolio.")
        return

    site_count = len({a["site_id"] for a in alerts})
    print(f"\n{'='*80}")
    print(f"  OPEN ALERTS — {datetime.now().strftime('%Y-%m-%d %H:%M')}  |  "
          f"{len(alerts)} alert(s) across {site_count} site(s)  ({elapsed:.1f}s)")
    print(f"{'='*80}\n")

    rows = [[a[c] for c in DISPLAY_COLS] for a in alerts]
    print(tabulate(rows, headers=DISPLAY_COLS, tablefmt="simple", maxcolwidths=40))

    unacked = sum(1 for a in alerts if not a.get("acknowledged"))
    high_impact = sum(1 for a in alerts if (a.get("alert_impact") or 0) >= 5)

    print(f"\n{'─'*60}")
    print(f"Sites with alerts : {site_count}")
    print(f"Unacknowledged    : {unacked}")
    print(f"High impact (≥5)  : {high_impact}")

def validate(alerts: list[dict]) -> list[str]:
    issues = []
    for a in alerts:
        if a.get("duration_hrs") is not None and a["duration_hrs"] < 0:
            issues.append(f"WARNING: alert {a['alert_id']} at {a['site_name']} has negative duration")
        if not a.get("alert_code"):
            issues.append(f"WARNING: alert {a['alert_id']} at {a['site_name']} has no alert_code")
    return issues

def write_to_db(alerts: list[dict]):
    from db.connection import get_connection
    conn = get_connection("om")
    now_utc = datetime.now(timezone.utc).isoformat()
    inserted = 0
    for a in alerts:
        existing = conn.execute(
            "SELECT incident_id FROM incident_tracker WHERE ae_alert_id = %s",
            (str(a["alert_id"]),)
        ).fetchone()
        if existing:
            print(f"  [SKIP] alert {a['alert_id']} already in incident_tracker (incident_id={existing['incident_id']})")
            continue
        # Map alert_code to priority and device_type
        code = int(a["alert_code"]) if str(a.get("alert_code", "")).isdigit() else 0
        if code in (418, 491):
            priority = "HIGH_PRIORITY"
        elif code == 614 and (a.get("alert_impact") or 0) >= 100:
            priority = "HIGH_PRIORITY"
        else:
            priority = "BATCH"
        device_type = {418: "SMA Inverter", 491: "SolarEdge Inverter"}.get(code, "Rule Tool")
        conn.execute("""
            INSERT INTO incident_tracker
                (ae_site_name, ae_inverter_name, ae_alert_id,
                 ae_site_numeric_id, ae_hardware_numeric_id,
                 device_type, fault_type, fault_details,
                 detected_at, status, priority, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            a["site_name"], a["device_description"] or "—", str(a["alert_id"]),
            str(a["site_id"]), str(a["device_id"]) if a["device_id"] else None,
            device_type, a["alert_description"][:100], a["device_description"],
            a["fired_at"], "open", priority, now_utc,
        ))
        inserted += 1
    conn.commit()
    conn.close()
    print(f"\n[WRITE] {inserted} new alert(s) inserted into incident_tracker")

def main():
    parser = argparse.ArgumentParser(description="Test AlsoEnergy Alerts API pathway")
    parser.add_argument("--write", action="store_true",
                        help="Write new alerts into incident_tracker (default: dry-run)")
    parser.add_argument("--csv", metavar="FILE",
                        help="Optional path to save results as CSV")
    parser.add_argument("--debug", action="store_true",
                        help="Print raw API responses")
    args = parser.parse_args()

    print(f"\nAlsoEnergy Alerts API Test — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"  Mode: {'WRITE to DB' if args.write else 'DRY RUN (no DB writes)'}")

    config = load_config()

    try:
        username, password = load_credentials(config)
        print(f"  Credentials: {username}\n")
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"\nERROR: {exc}")
        sys.exit(1)

    try:
        alerts, elapsed = asyncio.run(fetch_open_alerts(username, password, debug=args.debug))
    except Exception as exc:
        print(f"\nERROR: API fetch failed: {exc}")
        sys.exit(1)

    try:
        print_report(alerts, elapsed)
    except ImportError:
        # tabulate not installed — fall back to basic print
        print(f"\n  {len(alerts)} alert(s) returned in {elapsed:.1f}s")
        for a in alerts:
            print(f"  [{a['alert_code']}] {a['site_name']} | {a['device_description']} | "
                  f"{a['fired_at']} | {a['duration_hrs']}h | impact={a['alert_impact']}")

    issues = validate(alerts)
    if issues:
        print("\nValidation issues:")
        for issue in issues:
            print(f"  {issue}")
    elif alerts:
        print(f"\n[OK] Validation passed — {len(alerts)} alert(s), no anomalies detected")

    # Alert code reference
    seen_codes = {int(a["alert_code"]) for a in alerts if str(a.get("alert_code", "")).isdigit()}
    if seen_codes:
        print("\nAlert Code Notes:")
        for code in sorted(seen_codes):
            note = ALERT_CODE_NOTES.get(code, "")
            if note:
                print(f"  Code {code}: {note}")

    if args.csv:
        import csv
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=DISPLAY_COLS)
            writer.writeheader()
            for a in alerts:
                writer.writerow({c: a.get(c, "") for c in DISPLAY_COLS})
        print(f"\nCSV saved: {args.csv}")

    if args.write:
        write_to_db(alerts)
    else:
        print("\n[DRY RUN] Use --write to insert new alerts into incident_tracker")

if __name__ == "__main__":
    main()
