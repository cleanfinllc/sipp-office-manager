"""Unit tests for dispatch grouping — one open visit per (site, vendor).

Fairhaven - Civic Annex produced three separate vendor emails on 2026-06-14 for
INVERTER 12/13/14 — one Chint fault, one site, one day, one truck roll. Tickets
stay per-inverter (history and revenue attribution are per unit), but the vendor
gets a single dispatch listing every affected unit.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "3-dispatch.py"


@pytest.fixture(scope="module")
def dispatch():
    spec = importlib.util.spec_from_file_location("dispatch3", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _inc(incident_id, site, device, fault="2640 - Chint faults", day="2026-06-14"):
    return {
        "incident_id": incident_id, "ae_site_name": site, "ae_inverter_name": device,
        "fault_type": fault, "fault_details": "string fault", "detected_at": day,
        "priority": "HIGH_PRIORITY", "duration_at_detection": "3d",
    }


def _key(dispatch, inc, vendor_id=9):
    return dispatch._visit_key(inc, vendor_id)


# ── visit key: one open visit per (site, vendor) ────────────────────────────

def test_same_site_same_vendor_is_one_visit(dispatch):
    incidents = [_inc(146, "City of Fairhaven - Civic Annex", "INVERTER 12"),
                 _inc(147, "City of Fairhaven - Civic Annex", "INVERTER 13"),
                 _inc(148, "City of Fairhaven - Civic Annex", "INVERTER 14")]
    assert len({_key(dispatch, i) for i in incidents}) == 1


def test_different_fault_and_day_still_one_visit(dispatch):
    """Pine Hollow 2.7/2.8 (2026-10-01): an AE alert code vs "Underperforming",
    detected two months apart, same vendor — the old key sent two drafts."""
    a = _inc(153, "Pine Hollow", "Inverter - 2.8", fault="491 - SolarEdge", day="2026-06-18")
    b = _inc(325, "Pine Hollow", "Inverter - 2.7", fault="Underperforming", day="2026-08-13")
    a["site_id"] = b["site_id"] = 5
    assert _key(dispatch, a) == _key(dispatch, b)


def test_different_vendor_is_a_different_visit(dispatch):
    a = _inc(1, "Pine Hollow", "INV 1")
    a["site_id"] = 5
    assert _key(dispatch, a, vendor_id=3) != _key(dispatch, a, vendor_id=5)


def test_different_site_stays_separate(dispatch):
    a, b = _inc(1, "Site A", "INV 1"), _inc(2, "Site B", "INV 1")
    a["site_id"], b["site_id"] = 1, 2
    assert _key(dispatch, a) != _key(dispatch, b)


def test_locations_within_one_llc_share_a_visit(dispatch):
    """site_id is the LLC: Fairhaven Civic Annex and Well House are one crew trip."""
    a = _inc(1, "City of Fairhaven - Civic Annex", "INVERTER 12")
    b = _inc(2, "City of Fairhaven - Well House", "CELLULAR MODEM")
    a["site_id"] = b["site_id"] = 1
    assert _key(dispatch, a) == _key(dispatch, b)


def test_unresolved_site_falls_back_to_name(dispatch):
    a, b = _inc(1, "Entity7", "INV 1"), _inc(2, "entity7 ", "INV 2")
    a["site_id"] = b["site_id"] = None
    assert _key(dispatch, a) == _key(dispatch, b)


# ── email composition ───────────────────────────────────────────────────────

def test_sibling_block_lists_extra_units(dispatch):
    block = dispatch._sibling_block([
        _inc(147, "S", "INVERTER 13"), _inc(148, "S", "INVERTER 14")])
    assert "INVERTER 13" in block
    assert "INVERTER 14" in block
    assert "one visit should cover all" in block


def test_sibling_block_empty_for_single_incident(dispatch):
    assert dispatch._sibling_block([]) == ""
    assert dispatch._sibling_block(None) == ""


def test_single_incident_subject_unchanged(dispatch, monkeypatch):
    """The common case must render exactly as before this change."""
    monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
    monkeypatch.setattr(dispatch, "_llm_opening", lambda *a, **k: "Hello.")
    subject, body = dispatch.compose_dispatch_email(
        _inc(146, "City of Fairhaven - Civic Annex", "INVERTER 12"),
        {"company_name": "V", "dispatch_email": "v@x.com", "vendor_id": 1,
         "contact_name": "C"},
        None, None, {}, site_kw_dc=100,
    )
    assert "INVERTER 12" in subject
    assert "units" not in subject
    assert "TKT-00146" in subject
    assert "Also affected" not in body


def test_grouped_subject_names_unit_count_and_lists_all_tickets(dispatch, monkeypatch):
    monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
    monkeypatch.setattr(dispatch, "_llm_opening", lambda *a, **k: "Hello.")
    subject, body = dispatch.compose_dispatch_email(
        _inc(146, "City of Fairhaven - Civic Annex", "INVERTER 12"),
        {"company_name": "V", "dispatch_email": "v@x.com", "vendor_id": 1,
         "contact_name": "C"},
        None, None, {}, site_kw_dc=100,
        siblings=[_inc(147, "City of Fairhaven - Civic Annex", "INVERTER 13"),
                  _inc(148, "City of Fairhaven - Civic Annex", "INVERTER 14")],
    )
    assert "3 units" in subject
    # every ticket id must appear so the vendor can reference any of them
    for ref in ("TKT-00146", "TKT-00147", "TKT-00148"):
        assert ref in body
    assert "INVERTER 13" in body and "INVERTER 14" in body


# ── origin-aware grouping for non-generation work ───────────────────────────

def _site_work(incident_id, site, category, fault, origin, day="2026-07-31"):
    return {
        "incident_id": incident_id, "ae_site_name": site, "ae_inverter_name": "SITE",
        "fault_type": fault, "fault_details": "", "detected_at": day,
        "priority": "BATCH", "duration_at_detection": "", "origin": origin,
        "work_category": category,
    }


def test_reported_and_scheduled_work_share_one_visit(dispatch):
    """A reported wasp infestation and the quarterly wasp PM go to one vendor."""
    reported = _site_work(234, "Pine Hollow", "Vegetation/Pest Control",
                          "Vegetation/Pest Control", "vendor_email", "2026-07-30")
    scheduled = _site_work(236, "Pine Hollow", "Vegetation/Pest Control",
                           "Wasp Treatment & Nest Removal", "pm_scheduled", "2026-07-31")
    reported["site_id"] = scheduled["site_id"] = 5
    assert _key(dispatch, reported, 3) == _key(dispatch, scheduled, 3)


def test_different_trades_with_different_vendors_stay_separate(dispatch):
    """Panel washing is not merged into pest control — they route to different
    vendors by trade, and the visit is per vendor."""
    pest = _site_work(1, "Pine Hollow", "Vegetation/Pest Control", "Wasp", "pm_scheduled")
    wash = _site_work(2, "Pine Hollow", "Panel Washing", "Panel Washing", "pm_scheduled")
    pest["site_id"] = wash["site_id"] = 5
    assert _key(dispatch, pest, 3) != _key(dispatch, wash, 8)


def test_sibling_block_names_a_different_fault_and_location(dispatch):
    primary = _inc(153, "Pine Hollow", "Inverter - 2.8", fault="491 - SolarEdge")
    block = dispatch._sibling_block(
        [_inc(325, "Pine Hollow", "Inverter - 2.7", fault="Underperforming"),
         _inc(330, "Pine Hollow Pump", "Inverter - 1.1", fault="491 - SolarEdge")],
        primary)
    assert "Inverter - 2.7 — Underperforming" in block
    assert "Inverter - 1.1 — at Pine Hollow Pump" in block


def test_mixed_fault_visit_subject_says_multiple_issues(dispatch, monkeypatch):
    monkeypatch.setattr(dispatch, "_subject_prefix", lambda cfg: "")
    monkeypatch.setattr(dispatch, "_llm_opening", lambda *a, **k: "Hello.")
    subject, _ = dispatch.compose_dispatch_email(
        _inc(153, "Pine Hollow", "Inverter - 2.8", fault="491 - SolarEdge"),
        {"company_name": "V", "dispatch_email": "v@x.com", "vendor_id": 5,
         "contact_name": "C"}, None, None, {}, site_kw_dc=100,
        siblings=[_inc(325, "Pine Hollow", "Inverter - 2.7", fault="Underperforming")])
    assert "2 units" in subject and "multiple issues" in subject


def test_addon_names_the_open_visit_and_keeps_the_vendor_subject_clean(dispatch):
    subject, body = dispatch.as_visit_addon(
        "O&M Dispatch — Pine Hollow — Inverter - 2.5 — Fault [2026-10-01] [TKT-00400]",
        "Hi C,\n\nHello.\nDetails", [{"incident_id": 153}, {"incident_id": 325}])
    assert subject.startswith("O&M Dispatch — ADD TO OPEN VISIT — Pine Hollow")
    assert "SIPP" not in subject
    assert "TKT-00153, TKT-00325" in body
    assert body.startswith("Hi C,\n\nADDITIONAL ITEM FOR YOUR OPEN VISIT")


def test_site_level_sibling_block_names_the_job(dispatch):
    """'SITE' says nothing to a vendor — list the work item and its ticket."""
    block = dispatch._sibling_block([
        _site_work(236, "Pine Hollow", "Vegetation/Pest Control",
                   "Wasp Treatment & Nest Removal", "pm_scheduled")])
    assert "Wasp Treatment & Nest Removal" in block
    assert "TKT-00236" in block
    assert "SITE" not in block
