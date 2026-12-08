#!/usr/bin/env python3
"""backfill_incident_site_ids.py — Populate incident_tracker.site_id from alert site names.

Three matching passes over rows with site_id IS NULL (idempotent, re-runnable):
  1. EXACT   — ae_site_name matches inverter_registry.ae_site_name
  2. LLC     — ae_site_name matches site_registry.project_co (storage/reserve incidents
               insert the Project Co as the site name)
  3. FUZZY   — normalized containment against inverter_registry names + site_registry
               llc/short names, with school-abbreviation expansion (ES/MS/HS/JHS).
               Only applied when exactly ONE candidate matches.

Usage:
    python3 scripts/backfill_incident_site_ids.py            # apply
    python3 scripts/backfill_incident_site_ids.py --dry-run  # report only
"""
from __future__ import annotations

import argparse
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_ABBREV = {"es": "elementaryschool", "ms": "middleschool",
           "hs": "highschool", "jhs": "juniorhighschool"}


def _norm(name: str) -> str:
    """lowercase, expand school abbreviations as whole tokens, strip non-alnum."""
    tokens = re.split(r"[^a-z0-9]+", (name or "").lower())
    return "".join(_ABBREV.get(t, t) for t in tokens if t)


def backfill(dry_run: bool = False) -> int:
    from db.connection import get_connection

    with get_connection("om") as conn:
        nulls = conn.execute(
            "SELECT incident_id, ae_site_name FROM incident_tracker "
            "WHERE site_id IS NULL ORDER BY incident_id"
        ).fetchall()
        if not nulls:
            print("No incidents with NULL site_id — nothing to do.")
            return 0

        inv = conn.execute(
            "SELECT DISTINCT ae_site_name, site_id FROM inverter_registry "
            "WHERE ae_site_name IS NOT NULL"
        ).fetchall()
        sites = conn.execute(
            "SELECT site_id, project_co, short_name FROM site_registry"
        ).fetchall()

        exact = {r["ae_site_name"]: r["site_id"] for r in inv}
        by_llc = {r["project_co"]: r["site_id"] for r in sites}
        # candidates for fuzzy: normalized name -> site_id
        fuzzy_pool: dict[str, int] = {}
        for r in inv:
            fuzzy_pool[_norm(r["ae_site_name"])] = r["site_id"]
        for r in sites:
            fuzzy_pool[_norm(r["project_co"])] = r["site_id"]
            if r["short_name"]:
                fuzzy_pool[_norm(r["short_name"])] = r["site_id"]

        resolved: list[tuple[int, int, str]] = []   # (incident_id, site_id, how)
        unmatched: list[tuple[int, str]] = []
        for row in nulls:
            iid, name = row["incident_id"], row["ae_site_name"] or ""
            if name in exact:
                resolved.append((iid, exact[name], "exact"))
                continue
            if name in by_llc:
                resolved.append((iid, by_llc[name], "llc"))
                continue
            n = _norm(name)
            cands = set()
            if len(n) >= 8:  # avoid false positives on very short names
                for cn, sid in fuzzy_pool.items():
                    if n in cn or cn in n:
                        cands.add(sid)
            if len(cands) == 1:
                resolved.append((iid, cands.pop(), "fuzzy"))
            else:
                unmatched.append((iid, name))

        counts: dict[str, int] = {}
        for _, _, how in resolved:
            counts[how] = counts.get(how, 0) + 1
        print(f"NULL site_id rows: {len(nulls)} — resolvable: {len(resolved)} "
              f"({', '.join(f'{k}={v}' for k, v in sorted(counts.items()))}), "
              f"unmatched: {len(unmatched)}")
        for iid, name in unmatched:
            print(f"  UNMATCHED incident {iid}: {name!r}")

        if dry_run:
            print("[DRY RUN] no changes written")
            return len(unmatched)

        for iid, sid, _ in resolved:
            conn.execute(
                "UPDATE incident_tracker SET site_id = %s WHERE incident_id = %s",
                (sid, iid),
            )
        print(f"Updated {len(resolved)} incidents with site_id")
    return len(unmatched)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backfill incident_tracker.site_id")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    sys.exit(1 if backfill(dry_run=args.dry_run) and args.dry_run else 0)
