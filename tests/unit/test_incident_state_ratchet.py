"""Ratchet for design decision D8: incident status moves through
``core.incident_state.transition``.

A raw ``UPDATE incident_tracker SET ... status = ...`` rewrites a ticket's
lifecycle with its own idea of legal moves, ``closed_at`` and ``ae_normal_at``
(the source of three WS4 defects). New code must call ``transition``. The
allow-list below is the set of EXISTING raw writers, each with the reason it has
not been moved yet; it can only shrink — the test fails both when a new raw
writer appears and when an allow-listed one disappears (delete its entry).
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("core", "modules", "scripts", "dashboard", "agents")
SKIP_PARTS = {"__pycache__", "tests", "node_modules", ".venv"}

# A statement that updates incident_tracker and assigns a column literally named
# `status` (not dispatch_status / ae_status ...), or builds its SET list
# dynamically (cannot be proven not to).
_UPDATE = re.compile(r"UPDATE\s+incident_tracker\s+SET\s+(.*?)(?:WHERE|\"\"\"|\"\s*\)|\"\s*,)",
                     re.IGNORECASE | re.DOTALL)
_STATUS_ASSIGN = re.compile(r"(?<![\w.])status\s*=(?!=)", re.IGNORECASE)

# path -> (expected count, reason it still writes status directly)
ALLOWED = {
    "dashboard/blueprints/om.py": (
        1, "operator Close button; moves to transition('close') with the console rewrite"),
    "scripts/dedup-cleanup.py": (
        2, "one-off de-dup tool: dynamic merge SET list and a CLOSED duplicate; "
           "closes via transition('close') when the tool is next touched"),
    "modules/om-manager/scripts/3-dispatch.py": (
        2, "dispatch owns the DISPATCHED / re-dispatch moves (WS5 scope)"),
    "modules/om-manager/scripts/4-monitor-threads.py": (
        1, "thread monitor builds a dynamic SET from vendor replies (WS5 scope)"),
    "modules/om-manager/scripts/7-vendor-correspondence.py": (
        1, "vendor evidence confirms VENDOR_CONFIRMED (WS5 scope)"),
    "modules/om-manager/scripts/1-parse-alsoEnergy.py": (
        1, "enrich_incident's BATCH_QUEUE -> MONITORING re-entry on a HIGH_PRIORITY escalation"),
}


def _raw_status_writers() -> dict[str, int]:
    found: dict[str, int] = {}
    for d in SCAN_DIRS:
        for path in (REPO / d).rglob("*.py"):
            if SKIP_PARTS & set(path.relative_to(REPO).parts):
                continue
            rel = path.relative_to(REPO).as_posix()
            if rel == "core/incident_state.py":
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            n = 0
            for m in _UPDATE.finditer(text):
                set_clause = m.group(1)
                # dynamic SET list: `SET {set_clause}` / `SET {', '.join(...)}`
                if _STATUS_ASSIGN.search(set_clause) or set_clause.lstrip().startswith("{"):
                    n += 1
            if n:
                found[rel] = n
    return found


def test_no_new_raw_status_update_outside_incident_state():
    found = _raw_status_writers()
    allowed = {k: v[0] for k, v in ALLOWED.items()}
    new = {k: v for k, v in found.items() if v > allowed.get(k, 0)}
    assert not new, (
        "raw `UPDATE incident_tracker SET status` outside core/incident_state.py: "
        f"{new}. Use core.incident_state.transition(conn, incident, event) (D8); "
        "do NOT add to ALLOWED.")


def test_allow_list_only_shrinks():
    found = _raw_status_writers()
    stale = {k: (v[0], found.get(k, 0)) for k, v in ALLOWED.items() if found.get(k, 0) < v[0]}
    assert not stale, (
        f"these writers were migrated: lower or delete their ALLOWED entry "
        f"(path: (listed, actual)): {stale}")


def test_every_allow_list_entry_has_a_reason():
    assert all(reason.strip() for _n, reason in ALLOWED.values())


def test_the_ws4_scripts_have_no_raw_writer_left():
    """2-triage.py's status moves all go through transition()."""
    assert "modules/om-manager/scripts/2-triage.py" not in _raw_status_writers()
