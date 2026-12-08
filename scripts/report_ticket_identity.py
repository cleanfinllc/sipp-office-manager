#!/usr/bin/env python3
"""Report O&M tickets whose inverter_id FK disagrees with the inverter they name.

OPEN_WORK item 7b. Tickets #314 and #155 are both FK'd to ``inverter_id`` 89
("SMA CORE-1 62kW - Inv 1") while #155's ``ae_inverter_name`` says **Inv 2**.

How that happens is not a mystery once you read the matcher.
``1-parse-alsoEnergy.py::_find_registry_inverter`` resolves a name in three
tiers, and tier 3 is ``difflib.SequenceMatcher(...).ratio() >= 0.6``. The alerts
feed names the measurement point — ``SMA CORE-1 62kW - Inv 2 capacity (DC)`` —
and the registry stores the device, ``SMA CORE-1 62kW - Inv 1``. Those two
strings are ~0.97 similar: everything about them agrees except the one digit
that *is* the device's identity. Tier 3 cannot see that, so a fuzzy match
against the wrong unit beats no match at all.

**This script proposes. It never repairs.**

Same rule as ``scripts/extract_covenants.py``, and for the same reason: an
``inverter_id`` is what a dispatch, a quote, an approval and a vendor invoice
all hang off. Moving #155 from 89 to 90 silently re-parents its history, and a
bulk UPDATE over 121 FK'd tickets would do that to every row it happened to
score. A human decides which identity is correct; ``docs/internal/OPEN_WORK.md`` carries
#314/#155 on the do-not-attempt list for exactly that reason.

``tests/unit/test_ticket_identity_report.py`` fails the build if this file ever
grows an INSERT, UPDATE or DELETE.

Usage:
    python3 scripts/report_ticket_identity.py            # human-readable
    python3 scripts/report_ticket_identity.py --json     # machine-readable
    python3 scripts/report_ticket_identity.py --open-only # exclude CLOSED
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.inverter_names import normalize_inverter_name  # noqa: E402
from db.connection import get_connection  # noqa: E402

# What a finding means, worst first. The order is the report's order.
KIND_ORDER = ["cross_site", "name_mismatch", "shared_fk"]

KIND_LABEL = {
    "cross_site": "FK points at another site's inverter",
    "name_mismatch": "FK points at a different inverter than the ticket names",
    "shared_fk": "Two tickets naming different inverters share one FK",
}


def _fetch(conn, open_only: bool) -> tuple[list[dict], dict[int, dict], dict[int, list[dict]]]:
    where = "WHERE inverter_id IS NOT NULL"
    if open_only:
        where += " AND status <> 'CLOSED'"
    tickets = [dict(r) for r in conn.execute(f"""
        SELECT incident_id, ae_site_name, ae_inverter_name, site_id, inverter_id,
               device_type, origin, status, detected_at
        FROM incident_tracker
        {where}
        ORDER BY incident_id
    """).fetchall()]

    registry = {}
    by_site: dict[int, list[dict]] = {}
    for r in conn.execute("""
        SELECT inverter_id, site_id, ae_site_name, ae_inverter_name, ae_inverter_full
        FROM inverter_registry
    """).fetchall():
        row = dict(r)
        registry[row["inverter_id"]] = row
        by_site.setdefault(row["site_id"], []).append(row)
    return tickets, registry, by_site


def _candidates(ticket: dict, by_site: dict[int, list[dict]]) -> list[dict]:
    """Registry rows at the ticket's site whose name normalises to the same string.

    Matched on the normalised name only — never fuzzily. Fuzzy matching is what
    produced the defect; a proposal derived the same way would inherit it.
    """
    want = normalize_inverter_name(ticket["ae_inverter_name"])
    if not want:
        return []
    out = []
    for row in by_site.get(ticket["site_id"], []):
        for field in ("ae_inverter_name", "ae_inverter_full"):
            if normalize_inverter_name(row.get(field) or "") == want:
                out.append(row)
                break
    return out


def _proposal(ticket: dict, candidates: list[dict]) -> tuple[int | None, str]:
    if len(candidates) == 1:
        c = candidates[0]
        return c["inverter_id"], (
            f"exactly one inverter at this site normalises to the same name: "
            f"#{c['inverter_id']} {c['ae_inverter_name']!r}"
        )
    if not candidates:
        return None, ("no inverter at this site matches this name — the registry may be "
                      "missing the device, or the ticket's name may be wrong")
    ids = ", ".join(f"#{c['inverter_id']}" for c in candidates)
    return None, f"ambiguous — {len(candidates)} inverters match this name ({ids})"


def find_disagreements(conn, open_only: bool = False) -> list[dict]:
    """Every ticket whose FK and name disagree. Read-only by construction."""
    tickets, registry, by_site = _fetch(conn, open_only)
    findings: list[dict] = []

    for t in tickets:
        reg = registry.get(t["inverter_id"])
        if reg is None:
            findings.append({
                "kind": "name_mismatch",
                "incident_id": t["incident_id"],
                "site": t["ae_site_name"],
                "status": t["status"],
                "ticket_names": t["ae_inverter_name"],
                "fk_inverter_id": t["inverter_id"],
                "fk_names": None,
                "proposed_inverter_id": None,
                "evidence": "inverter_id has no row in inverter_registry",
            })
            continue

        ticket_norm = normalize_inverter_name(t["ae_inverter_name"])
        fk_norm = normalize_inverter_name(reg["ae_inverter_name"])
        fk_full_norm = normalize_inverter_name(reg.get("ae_inverter_full") or "")
        names_agree = ticket_norm in (fk_norm, fk_full_norm)
        sites_agree = reg["site_id"] == t["site_id"]

        if names_agree and sites_agree:
            continue

        candidates = _candidates(t, by_site)
        proposed, why = _proposal(t, candidates)
        findings.append({
            "kind": "cross_site" if not sites_agree else "name_mismatch",
            "incident_id": t["incident_id"],
            "site": t["ae_site_name"],
            "status": t["status"],
            "ticket_names": t["ae_inverter_name"],
            "fk_inverter_id": t["inverter_id"],
            "fk_names": reg["ae_inverter_name"],
            "proposed_inverter_id": proposed,
            "evidence": why if not sites_agree else why,
        })

    # Second net: two tickets naming different inverters cannot both be right
    # about one FK. Reported only for groups the name check did not already
    # explain — a group containing a known mismatch resolves when that mismatch
    # is repaired, and listing it twice would inflate the count.
    explained = {f["incident_id"] for f in findings}
    shared: dict[int, list[dict]] = {}
    for t in tickets:
        shared.setdefault(t["inverter_id"], []).append(t)
    for inverter_id, group in sorted(shared.items()):
        names = {normalize_inverter_name(g["ae_inverter_name"]) for g in group}
        if len(names) < 2:
            continue
        if any(g["incident_id"] in explained for g in group):
            continue
        reg = registry.get(inverter_id)
        first = min(group, key=lambda g: g["incident_id"])
        findings.append({
            "kind": "shared_fk",
            "incident_id": first["incident_id"],
            "site": first["ae_site_name"],
            "status": first["status"],
            "ticket_names": " | ".join(sorted(names)),
            "fk_inverter_id": inverter_id,
            "fk_names": reg["ae_inverter_name"] if reg else None,
            "proposed_inverter_id": None,
            "evidence": (
                f"{len(group)} tickets share inverter_id {inverter_id} while naming "
                f"{len(names)} different inverters: "
                + ", ".join(f"#{g['incident_id']} {g['ae_inverter_name']!r}" for g in group)
            ),
        })

    findings.sort(key=lambda f: (KIND_ORDER.index(f["kind"]), f["incident_id"]))
    return findings


def _print_report(findings: list[dict], open_only: bool) -> None:
    scope = "open tickets" if open_only else "all tickets"
    print(f"\nTicket identity report — {scope}")
    print("=" * 78)
    if not findings:
        print("No disagreement between any ticket's inverter_id and the inverter it names.")
        return

    for kind in KIND_ORDER:
        group = [f for f in findings if f["kind"] == kind]
        if not group:
            continue
        print(f"\n{KIND_LABEL[kind]}  ({len(group)})")
        print("-" * 78)
        for f in group:
            print(f"  #{f['incident_id']}  [{f['status']}]  {f['site']}")
            print(f"      ticket names : {f['ticket_names']!r}")
            print(f"      FK  {f['fk_inverter_id']} is    : {f['fk_names']!r}")
            if f["proposed_inverter_id"] is not None:
                print(f"      PROPOSED     : inverter_id {f['proposed_inverter_id']}")
            print(f"      evidence     : {f['evidence']}")

    print("\n" + "=" * 78)
    print(f"{len(findings)} finding(s). Nothing was changed.")
    print("These are proposals for a human. An inverter_id is what a dispatch, quote,")
    print("approval and vendor invoice all hang off — re-parenting one silently rewrites")
    print("that history. Repair the FK by hand after deciding which identity is correct.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--open-only", action="store_true",
                    help="exclude CLOSED tickets (a closed ticket's identity is history)")
    args = ap.parse_args()

    conn = get_connection("om")
    try:
        findings = find_disagreements(conn, open_only=args.open_only)
    finally:
        conn.close()

    if args.json:
        print(json.dumps({"findings": findings, "count": len(findings)},
                         indent=2, default=str))
    else:
        _print_report(findings, args.open_only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
