"""Pins unknown-vs-zero semantics for the daily CF pipeline.

The incident this protects: every failure to read a CF number became 0.0, which
downstream read as "dead inverter" → non-working → HIGH_PRIORITY dispatch ticket,
and the resulting site average (a mean over all inverters including the zeros)
masked real underperformers. These tests pin:
  - an unreadable reading is None (unknown), never 0.0
  - an unknown is never classified as a fault ('unknown', not 'non-working')
  - classify_inverters treats a missing reading as Unknown AND excludes
    unknowns + non-working from the site average
  - the brief parser turns an unparseable CF cell into None, not 0.0
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_SCRIPT = (
    REPO_ROOT / "modules" / "om-manager" / "scripts" / "1-parse-alsoEnergy.py"
)


def _load_module(name: str, path: Path):
    path_str = str(path)
    for mod_name, mod in list(sys.modules.items()):
        if getattr(mod, "__file__", None) == path_str:
            return mod
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(REPO_ROOT))
    spec.loader.exec_module(mod)
    sys.modules[name] = mod
    return mod


_parse = _load_module("parse_alsoenergy", _SCRIPT)
_cf = _load_module("cf_report_lib",
                   REPO_ROOT / "modules" / "om-manager" / "lib" / "cf_report_lib.py")


def test_reclassify_unknown_never_fault():
    """cf_pct None -> 'unknown', never 'non-working' or a ticket."""
    status = _parse._reclassify_status("normal", None, 22.29)
    assert status == "unknown"


def test_reclassify_measured_zero_still_non_working():
    """A measured 0.0 is real data and must classify as non-working."""
    status = _parse._reclassify_status("normal", 0.0, 22.29)
    assert status == "non-working"


def test_brief_parser_unreadable_cf_is_none():
    """An unparseable CF cell becomes None, never 0.0."""
    html = (
        "<table><tr><th>Site Name</th><th>Inverter ID</th>"
        "<th>Inverter CF (%)</th><th>Local Site Avg (%)</th><th>Status</th></tr>"
        "<tr><td>Crestline Harborview</td><td>SMA CORE-1 62kW - Inv 1</td>"
        "<td>N/A</td><td>22.29</td><td>normal</td></tr>"
        "</table>"
    )
    rows = _parse._parse_brief_rows("", html)
    assert len(rows) == 1
    assert rows[0]["cf_pct"] is None, "unparseable CF must be None, not 0.0"


def test_classify_unknown_status_and_clean_average():
    """Missing reading -> Unknown; site avg excludes unknowns AND non-working."""
    inverters = [
        {"hardwareId": 1, "siteId": 91008, "name": "Inv 1"},
        {"hardwareId": 2, "siteId": 91008, "name": "Inv 2"},
        {"hardwareId": 3, "siteId": 91008, "name": "Inv 3"},
        {"hardwareId": 4, "siteId": 91008, "name": "Inv 4"},
    ]
    cf_data = {
        1: None,        # unknown — no readable value
        2: 0.0,         # measured zero = non-working
        3: 40.0,        # healthy producer
        4: 60.0,        # healthy producer
    }
    classified = _cf.classify_inverters(inverters, cf_data)
    by_name = {c["name"]: c for c in classified}

    assert by_name["Inv 1"]["api_status"] == "Unknown"
    assert by_name["Inv 1"]["cf_pct"] is None
    assert by_name["Inv 2"]["api_status"] == "Non-Working"
    assert by_name["Inv 3"]["api_status"] == "Normal"
    assert by_name["Inv 4"]["api_status"] == "Normal"

    # Site average excludes both the unknown AND the non-working 0.0:
    # mean(40, 60) = 50, NOT mean(None, 0, 40, 60) = 25.
    assert by_name["Inv 3"]["site_avg_cf"] == 50.0