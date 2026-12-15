"""Unit tests for vendor-reported site-issue intake.

AlsoEnergy only sees electrons, so a wasp nest, weeds or a blocked gate never
enter the pipeline. This intake opens incidents from vendor email with
origin='vendor_email'. The guards matter more than the happy path: a bogus
ticket costs a dispatch and someone's time closing it.
"""
from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
SCRIPT = ROOT / "modules" / "om-manager" / "scripts" / "6-vendor-reports.py"


@pytest.fixture(scope="module")
def vr():
    spec = importlib.util.spec_from_file_location("vendor_reports", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Row(dict):
    pass


class _Conn:
    def __init__(self, sites=None, vendors=None):
        self.sites = sites if sites is not None else [
            _Row(site_id=5, project_co="Pine Hollow Grange Solar LLC",
                 short_name="Pine Hollow"),
            _Row(site_id=1, project_co="Fairhaven Solar LLC", short_name="Fairhaven"),
        ]
        # Mirrors the real table, INCLUDING the two facts that produced the
        # 2026-09-10 misroutes: several vendors share a consumer email domain,
        # and a vendor's trade is independent of which sites they cover.
        self.vendors = vendors if vendors is not None else [
            _Row(vendor_id=3, company_name="Acme Pest",
                 specialty="Vegetation/Pest Control",
                 dispatch_email="ops@acmepest.example"),
            _Row(vendor_id=4, company_name="AlsoEnergy", specialty="Monitoring/Software",
                 dispatch_email="cases@alsoenergy.com"),
            _Row(vendor_id=5, company_name="Summit Solar", specialty="O&M/Service",
                 dispatch_email="service@summitsolar.example"),
            _Row(vendor_id=7, company_name="Ridgeline", specialty="O&M/Service",
                 dispatch_email="pinehollow.owner@yahoo.com"),
            _Row(vendor_id=9, company_name="Keystone Electric", specialty="O&M/Service",
                 dispatch_email="jordan.smith@yahoo.com"),
            _Row(vendor_id=1, company_name="Volt Design Group",
                 specialty="Electrical/Equipment", dispatch_email="ops@voltdesign.example"),
        ]
        # (site_id, vendor_id, primary_vendor)
        self.assignments = [
            (5, 3, 0),   # Pine Hollow  <- Acme Pest      (pest)
            (5, 5, 0),   # Pine Hollow  <- Summit Solar    (O&M)
            (5, 1, 0),   # Pine Hollow  <- Keystone Electric
            (1, 9, 0),   # Fairhaven     <- Keystone Electric (O&M)
            (1, 1, 0),   # Fairhaven     <- Keystone Electric     (electrical)
            (4, 7, 0),   # Lakeside SD  <- Ridgeline               (O&M) -- NOT Fairhaven
        ]

    def execute(self, sql, params=None):
        s = sql.lower()
        if "from site_registry" in s:
            return _Cur(self.sites)
        if "monitoring/software" in s:
            return _Cur([v for v in self.vendors if v["specialty"] == "Monitoring/Software"])
        if "vendor_site_assignments" in s:
            site_id, specialty = params[0], params[1]
            by_id = {v["vendor_id"]: v for v in self.vendors}
            hits = [(prim, by_id[vid]) for (sid, vid, prim) in self.assignments
                    if sid == site_id and vid in by_id
                    and by_id[vid]["specialty"] == specialty
                    and by_id[vid]["dispatch_email"]]
            hits.sort(key=lambda t: (-t[0], t[1]["vendor_id"]))
            return _Cur([v for _p, v in hits])
        if "from vendor_contacts" in s and "specialty = " in s:
            return _Cur([v for v in self.vendors if v["specialty"] == (params or [""])[0]])
        if "from incident_tracker" in s:
            return _Cur([])
        return _Cur([])

    def commit(self):
        pass


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


# ── site resolution (fails closed) ──────────────────────────────────────────

@pytest.mark.parametrize("hint,expected_id", [
    ("Wasp Infestation - Pine Hollow", 5),
    ("pine hollow grange", 5),
    ("Fairhaven", 1),
])
def test_resolves_known_sites(vr, hint, expected_id):
    site_id, name = vr.resolve_site(_Conn(), hint)
    assert site_id == expected_id
    assert name


def test_unresolved_site_returns_none_not_the_hint(vr):
    """Returning the raw hint created a 'site' named after the email subject."""
    site_id, name = vr.resolve_site(_Conn(), "RE: Quote for the wasp nest job")
    assert site_id is None
    assert name is None


def test_empty_hint_returns_none(vr):
    assert vr.resolve_site(_Conn(), "") == (None, None)


# ── vendor routing ──────────────────────────────────────────────────────────

def test_routes_by_trade_at_the_reporting_site(vr):
    assert vr.find_vendor_by_specialty(
        _Conn(), "Vegetation/Pest Control", 5)["company_name"] == "Acme Pest"
    assert vr.find_vendor_by_specialty(
        _Conn(), "Electrical/Equipment", 1)["company_name"] == "Volt Design Group"


def test_a_reporting_vendor_is_not_assigned_their_own_report(vr):
    """REPLACES test_prefers_sender_when_they_are_a_known_vendor, which asserted
    this defect as intended behaviour and so passed on both sides of it.

    Summit reports a wasp nest at Pine Hollow. Summit is an O&M/Service
    contractor; the pest vendor for that site is Acme Pest. Production
    incidents 313, 315, 321, 342, 343 and 272 were all dispatched back to the
    vendor who reported them. The person telling you about a wasp nest is not
    the person you hire to remove it.
    """
    v = vr.find_vendor_by_specialty(_Conn(), "Vegetation/Pest Control", 5)
    assert v["company_name"] == "Acme Pest"
    assert v["company_name"] != "Summit Solar"


def test_a_shared_email_domain_cannot_choose_the_vendor(vr):
    """The Fairhaven misroute to an out-of-state vendor.

    The old lookup was `lower(dispatch_email) LIKE '%@<sender domain>'`. Two
    vendors share yahoo.com, so Jordan Smith reporting a Fairhaven fault from a
    yahoo.com address matched Ridgeline's pinehollow.owner@yahoo.com and three tickets
    (333, 347, 350) were dispatched to a contractor in another state. Ridgeline is not
    assigned to Fairhaven at all — nothing about the sender may override that.
    """
    v = vr.find_vendor_by_specialty(_Conn(), "O&M/Service", 1)      # Fairhaven
    assert v["company_name"] == "Keystone Electric"
    assert v["company_name"] != "Ridgeline"


def test_no_vendor_of_that_trade_at_that_site_returns_none(vr):
    """Fail closed. Falling back to whoever answers is what sent pest work to
    an electrician; an unassigned ticket is the honest outcome."""
    assert vr.find_vendor_by_specialty(_Conn(), "Panel Washing", 1) is None
    assert vr.find_vendor_by_specialty(_Conn(), "Vegetation/Pest Control", 1) is None


def test_site_is_required(vr):
    """site_id was resolved one line above the old call and simply not passed."""
    assert vr.find_vendor_by_specialty(_Conn(), "O&M/Service", None) is None


def test_routing_never_reads_the_sender():
    """Derived, not a spot check: the sender must not reach vendor selection at
    all. A signature narrowed to (conn, category, site_id) is the guarantee."""
    import inspect
    spec = importlib.util.spec_from_file_location("vendor_reports", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    params = list(inspect.signature(mod.find_vendor_by_specialty).parameters)
    assert "sender" not in params, params
    src = inspect.getsource(mod.find_vendor_by_specialty)
    assert "dispatch_email LIKE" not in src and "LIKE ?" not in src


def test_monitoring_domains_include_provider(vr):
    domains = vr._monitoring_domains(_Conn())
    assert "alsoenergy.com" in domains


def test_monitoring_names_detected(vr):
    assert "alsoenergy" in vr._monitoring_names(_Conn())


# ── quoted-history stripping ────────────────────────────────────────────────

def test_strip_quoted_removes_history(vr):
    """A bare 'Thanks!' must not inherit the problem text from the quote block."""
    raw = ("Thanks, Alex!\n"
           "________________________________\n"
           "From: Alex Operator\n"
           "Subject: Re: Wasp Infestation\n"
           "There is a large wasp nest on the combiner box.\n")
    out = vr._strip_quoted(raw)
    assert "Thanks" in out
    assert "wasp nest" not in out


def test_strip_quoted_handles_gmail_style(vr):
    raw = "Confirmed.\nOn Tue, Jul 29, 2026 at 9:00 AM Someone wrote:\n> original problem here"
    out = vr._strip_quoted(raw)
    assert "Confirmed" in out
    assert "original problem" not in out


def test_strip_quoted_keeps_a_plain_message(vr):
    raw = "We found a wasp nest near the inverter pad at Pine Hollow."
    assert "wasp nest" in vr._strip_quoted(raw)


# ── payload flattening ──────────────────────────────────────────────────────

def test_body_text_reads_simple_payload(vr):
    data = base64.urlsafe_b64encode(b"hello there").decode()
    assert vr._body_text({"body": {"data": data}}) == "hello there"


def test_body_text_finds_nested_plain_part(vr):
    data = base64.urlsafe_b64encode(b"nested body").decode()
    payload = {"parts": [{"mimeType": "text/html", "body": {}},
                         {"mimeType": "text/plain", "body": {"data": data}}]}
    assert vr._body_text(payload) == "nested body"


def test_body_text_empty_when_absent(vr):
    assert vr._body_text({"parts": []}) == ""


# ── work categories line up with vendor specialties ─────────────────────────

def test_categories_match_vendor_specialty_values(vr):
    """work_category is the routing key into vendor_contacts.specialty."""
    assert "Vegetation/Pest Control" in vr.WORK_CATEGORIES
    assert "Panel Washing" in vr.WORK_CATEGORIES
    assert "O&M/Service" in vr.WORK_CATEGORIES
