#!/usr/bin/env python3
"""Sale-Leaseback — generate rent schedules from config/leases.json."""
import argparse
import json
import sys
from pathlib import Path
from datetime import date

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from db.connection import get_connection
from core.finance.leaseback import generate_slb_schedule, classify_lease_asc842

def main():
    parser = argparse.ArgumentParser(description="Sale-Leaseback engine")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    from core.config_loader import config_path
    cfg_path = config_path("leases.json")
    if not cfg_path.exists():
        print("[WARN] config/leases.json not found"); return

    with open(cfg_path) as f:
        leases = json.load(f).get("leases", [])

    for slb in leases:
        lease_type = classify_lease_asc842(slb)
        rent_steps = slb.get("rent_steps") or []
        # Term comes from the step schedule when present (exact), else term_years.
        if rent_steps:
            term_months = sum(int(s.get("months", 0)) for s in rent_steps)
        else:
            term_months = int(round(slb.get("term_years", 10) * 12))
        ext_id = slb.get("id")

        with get_connection("finance") as conn:
            row = conn.execute(
                "SELECT slb_id FROM sale_leasebacks WHERE ext_id = ?",
                (ext_id,)
            ).fetchone()
            if row:
                slb_id = row["slb_id"]
            else:
                ins = conn.execute(
                    """INSERT INTO sale_leasebacks
                       (ext_id, project_co, site_label, lessor, sale_price, sale_date,
                        start_date, term_years, term_months, lease_type,
                        base_rent_monthly, rent_steps, ebo_month, ebo_date, ebo_price,
                        eol_residual_pct, itc_passed_to_lessor)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?::jsonb, ?, ?, ?, ?, ?)
                       RETURNING slb_id""",
                    (ext_id, slb["project_co"], slb.get("site_label"), slb.get("lessor"),
                     slb.get("sale_price", 0), slb.get("start_date"),
                     slb.get("start_date"), slb.get("term_years"), term_months, lease_type,
                     slb.get("base_rent_monthly", 0), json.dumps(rent_steps),
                     slb.get("ebo_month"), slb.get("ebo_date"), slb.get("ebo_price", 0),
                     slb.get("eol_residual_pct"), slb.get("itc_passed_to_lessor", True))
                ).fetchone()
                slb_id = ins["slb_id"]

        start = date.fromisoformat(slb["start_date"]) if slb.get("start_date") else date.today()
        schedule = generate_slb_schedule(
            slb_id=slb_id, base_rent=slb.get("base_rent_monthly", 0),
            term_months=term_months, start_date=start,
            rent_escalator_pct=slb.get("rent_escalator_pct", 0),
            escalator_anniversary=slb.get("escalator_anniversary"),
            lease_type=lease_type,
            implicit_rate_pct=slb.get("implicit_rate_pct", 0),
            rent_steps=rent_steps,
        )

        if args.dry_run:
            print(f"[DRY RUN] {slb['project_co']}: {len(schedule)} periods, type={lease_type}")
            continue

        with get_connection("finance") as conn:
            for row in schedule:
                conn.execute(
                    """INSERT INTO slb_schedule (slb_id, period_no, due_date, rent_due,
                       interest_component, principal_component, paid)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (slb_id, period_no) DO UPDATE SET
                       rent_due=EXCLUDED.rent_due""",
                    (row["slb_id"], row["period_no"], row["due_date"],
                     row["rent_due"], row["interest_component"],
                     row["principal_component"], row["paid"])
                )
        print(f"[OK] {slb['project_co']}: {len(schedule)} rent rows written")

    print("=== Sale-Leaseback Complete ===")

if __name__ == "__main__":
    main()
