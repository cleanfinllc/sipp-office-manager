"""Dispatch-side vendor selection must respect the TRADE, not just the site.

`work_category` has always been documented as mapping to
`vendor_contacts.specialty`, and nothing in `3-dispatch.py` enforced it. That
mattered the moment intake stopped guessing: when intake leaves `vendor_id`
NULL, the site tiers below happily hand a wasp nest to the site's general O&M
contractor — the same wrong answer the old intake produced, reached a different
way.

Pairs with tests/unit/test_vendor_report_intake.py, which covers the intake
half. Both halves have to agree or the bug simply moves.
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
    spec = importlib.util.spec_from_file_location("dispatch", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Row(dict):
    def keys(self):          # sqlite3.Row / psycopg surface
        return super().keys()


VENDORS = {
    3: _Row(vendor_id=3, company_name="Acme Pest",
            specialty="Vegetation/Pest Control", dispatch_email="ops@acmepest.example"),
    5: _Row(vendor_id=5, company_name="Summit Solar",
            specialty="O&M/Service", dispatch_email="service@summitsolar.example"),
    9: _Row(vendor_id=9, company_name="Keystone Electric",
            specialty="O&M/Service", dispatch_email="jordan.smith@yahoo.com"),
    1: _Row(vendor_id=1, company_name="Volt Design Group",
            specialty="Electrical/Equipment", dispatch_email="ops@voltdesign.example"),
    7: _Row(vendor_id=7, company_name="Ridgeline",
            specialty="O&M/Service", dispatch_email="pinehollow.owner@yahoo.com"),
}
# (site_id, vendor_id, primary_vendor)
ASSIGNMENTS = [(5, 3, 0), (5, 5, 1), (5, 1, 0), (1, 9, 0), (1, 1, 0), (4, 7, 1)]


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Conn:
    def execute(self, sql, params=None):
        s = " ".join(sql.lower().split())
        params = params or ()
        if "from vendor_contacts where vendor_id" in s:
            v = VENDORS.get(params[0])
            return _Cur([v] if v and v["dispatch_email"] else [])
        if "vendor_site_assignments" in s:
            site_id = params[0]
            specialty = params[1] if len(params) > 1 else None
            hits = []
            for sid, vid, prim in ASSIGNMENTS:
                if sid != site_id:
                    continue
                v = VENDORS[vid]
                if specialty is not None and v["specialty"] != specialty:
                    continue
                if "vc.specialty in" in s and v["specialty"] not in (
                        "O&M/Service", "O&M / Service", "Preventative Maintenance"):
                    continue
                hits.append((prim, v))
            hits.sort(key=lambda t: (-t[0], t[1]["vendor_id"]))
            return _Cur([v for _p, v in hits])
        return _Cur([])


def _incident(**kw):
    base = dict(site_id=None, vendor_id=None, work_category=None,
                ae_site_name="", ae_inverter_name="SITE")
    base.update(kw)
    return _Row(**base)


def test_pest_work_goes_to_the_pest_vendor_not_the_site_om(dispatch):
    """Pine Hollow's PRIMARY vendor is Summit (O&M/Service). A wasp ticket must
    still reach Acme Pest."""
    v = dispatch.find_vendor_for_incident(
        _Conn(), _incident(site_id=5, work_category="Vegetation/Pest Control"))
    assert v["company_name"] == "Acme Pest"


def test_electrical_work_goes_to_the_electrical_vendor(dispatch):
    v = dispatch.find_vendor_for_incident(
        _Conn(), _incident(site_id=1, work_category="Electrical/Equipment"))
    assert v["company_name"] == "Volt Design Group"


def test_no_vendor_of_that_trade_leaves_the_ticket_unassigned(dispatch):
    """Fail closed rather than fall through to the site's general O&M vendor —
    falling through is the defect, wearing a different hat."""
    assert dispatch.find_vendor_for_incident(
        _Conn(), _incident(site_id=1, work_category="Vegetation/Pest Control")) is None


def test_telemetry_tickets_keep_the_site_tiers(dispatch):
    """An alsoenergy fault carries no work_category and must still route to the
    site's primary O&M vendor."""
    v = dispatch.find_vendor_for_incident(_Conn(), _incident(site_id=5))
    assert v["company_name"] == "Summit Solar"


def test_a_preset_vendor_still_wins(dispatch):
    """PM work orders carry the contractor from pm_schedule.assigned_to."""
    v = dispatch.find_vendor_for_incident(
        _Conn(), _incident(site_id=5, vendor_id=1,
                           work_category="Vegetation/Pest Control"))
    assert v["company_name"] == "Volt Design Group"
