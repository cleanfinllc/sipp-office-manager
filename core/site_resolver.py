"""One site resolver (design decision D6).

Three scripts each resolved a free-text site mention differently:
``6-vendor-reports`` took the FIRST substring hit over an unordered scan (so
"Cedar Falls" or "NVSD" silently picked whichever of several NVSD sites came
first), ``3-dispatch`` accepted a difflib ratio of 0.55 and then OVERWROTE the
ticket's ``ae_site_name`` with its guess, and ``1-parse-alsoEnergy`` used 0.72.
A ticket sent to the wrong site carries the wrong name and address to a real
vendor, so the rule here is: **return a match only when it is unique**, never
rewrite the caller's name, and answer ``(None, None)`` otherwise — the ticket
is then unassigned for a human, which is the honest outcome.
"""
from __future__ import annotations

MIN_REVERSE_LEN = 4   # "hint in field" is only trusted for hints this long


def _norm(s) -> str:
    return " ".join((s or "").lower().split())


def _pick(candidates: dict):
    """``{site_id: name}`` -> ``(site_id, name)`` iff exactly one site."""
    if len(candidates) == 1:
        site_id, name = next(iter(candidates.items()))
        return site_id, name
    return None, None


def resolve_site(conn, site_hint: str):
    """``(site_id, site_name)`` for a free-text site mention, or ``(None, None)``.

    Exact (case-insensitive) match on ``short_name`` / ``project_co`` wins if it
    names one site. Otherwise a substring match in either direction counts, but
    only when it names exactly ONE distinct site. If the registry yields nothing,
    AE site names already seen on incidents are tried under the same rule.
    """
    hint = _norm(site_hint)
    if not hint:
        return None, None

    rows = conn.execute(
        "SELECT site_id, project_co, short_name FROM site_registry").fetchall()

    exact: dict = {}
    partial: dict = {}
    for r in rows:
        for field in (r["short_name"], r["project_co"]):
            f = _norm(field)
            if not f:
                continue
            if f == hint:
                exact[r["site_id"]] = r["project_co"]
            elif f in hint or (len(hint) >= MIN_REVERSE_LEN and hint in f):
                partial[r["site_id"]] = r["project_co"]
    if exact:
        site_id, name = _pick(exact)
        if site_id is not None:
            return site_id, name
        return None, None          # two sites share the exact name: ambiguous
    if partial:
        return _pick(partial)      # unique or None — never "first one wins"

    seen_rows = conn.execute(
        "SELECT DISTINCT ae_site_name, site_id FROM incident_tracker "
        "WHERE ae_site_name IS NOT NULL").fetchall()
    seen_exact: dict = {}
    seen_partial: dict = {}
    for r in seen_rows:
        name = _norm(r["ae_site_name"])
        if not name:
            continue
        key = r["site_id"] if r["site_id"] is not None else name
        if name == hint:
            seen_exact[key] = r["ae_site_name"]
        elif name in hint or (len(hint) >= MIN_REVERSE_LEN and hint in name):
            seen_partial[key] = r["ae_site_name"]
    if seen_exact:
        return _pick(seen_exact) if len(seen_exact) == 1 else (None, None)
    if seen_partial:
        sid, nm = _pick(seen_partial)
        return (sid if isinstance(sid, int) else None), nm
    return None, None
