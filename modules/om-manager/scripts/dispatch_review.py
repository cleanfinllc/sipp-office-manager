"""LLM review of a vendor visit before its draft is created — REVIEW ONLY.

Grouping and vendor selection are deterministic code in ``3-dispatch.py``
(one open visit per (site, vendor)). This module asks the model to *judge*
that decision and flag anything that looks wrong:

- ``wrong_vendor``   — the vendor's trade does not fit the work (a wasp nest
  sent to the inverter crew; an inverter fault sent to pest control), or a
  better-fitting vendor assigned to the site exists.
- ``bad_grouping``   — items combined into one visit that should not be (e.g.
  far-apart locations, unrelated trades for a vendor who does only one).
- ``duplicate``      — a new item that restates an issue already open on the
  visit.
- ``other``          — anything else a dispatcher should look at.

It NEVER changes the vendor, the grouping, the recipients or the draft — same
rule as covenant extraction and ticket identity in this repo: a model may
propose and flag; a human decides. A failed or unparseable review returns
``None`` and is reported as "review unavailable", never as a pass and never
as a block: the draft is still created, because a human reviews every vendor
draft before it is sent anyway.
"""
from __future__ import annotations

import json
from typing import Callable, Optional

from core.prompts import render

FLAG_TYPES = ("wrong_vendor", "bad_grouping", "duplicate", "other")

# Prompt text is tracked config (config/prompts/om_dispatch_review.md). The
# user message is the JSON payload from build_review_input — data only.
SYSTEM = render("om_dispatch_review")


def _item(inc) -> dict:
    def g(k):
        try:
            return inc[k]
        except (KeyError, IndexError, TypeError):
            return None
    return {
        "ticket": f"TKT-{g('incident_id'):05d}" if g("incident_id") else None,
        "location": g("ae_site_name"),
        "device": g("ae_inverter_name"),
        "fault_or_work": g("work_category") or g("fault_type"),
        "details": (g("fault_details") or "")[:200],
        "origin": g("origin") or "alsoenergy",
    }


def build_review_input(vendor, members, open_visit, site_vendors) -> str:
    payload = {
        "chosen_vendor": {"company": vendor["company_name"],
                          "specialty": vendor["specialty"]},
        "vendors_assigned_to_site": [
            {"company": v["company_name"], "specialty": v["specialty"]}
            for v in site_vendors],
        "items_in_this_visit": [_item(m) for m in members],
        "already_open_with_this_vendor_here": [_item(m) for m in open_visit],
    }
    return json.dumps(payload, indent=1, default=str)


def normalise(result) -> Optional[dict]:
    """Coerce a model answer into {"ok": bool, "flags": [...]}, or None."""
    if not isinstance(result, dict) or "ok" not in result:
        return None
    flags = []
    for f in result.get("flags") or []:
        if not isinstance(f, dict):
            continue
        t = f.get("type") if f.get("type") in FLAG_TYPES else "other"
        detail = str(f.get("detail") or "").strip()
        if not detail:
            continue
        flags.append({"type": t, "detail": detail[:300],
                      "suggested_vendor": f.get("suggested_vendor") or None})
    # A model that says ok=false but names nothing gives a human nothing to act
    # on; one that says ok=true but lists flags is reporting problems. Trust the
    # flags, not the boolean.
    return {"ok": not flags, "flags": flags}


def review_visit(vendor, members, open_visit, site_vendors,
                 llm: Optional[Callable[[str, str], Optional[dict]]] = None
                 ) -> Optional[dict]:
    """Return {"ok", "flags"} or None when the review could not be obtained."""
    if llm is None:
        try:
            from core.gemini_helper import call_gemini_json
        except Exception:
            return None
        llm = lambda s, u: call_gemini_json(s, u, retries=1)  # noqa: E731
    try:
        raw = llm(SYSTEM, build_review_input(vendor, members, open_visit, site_vendors))
    except Exception:
        return None
    return normalise(raw)


def format_flags(review: Optional[dict]) -> str:
    if review is None:
        return "review unavailable"
    if review["ok"]:
        return "ok"
    return "; ".join(
        f"{f['type']}: {f['detail']}"
        + (f" (suggest {f['suggested_vendor']})" if f.get("suggested_vendor") else "")
        for f in review["flags"])
