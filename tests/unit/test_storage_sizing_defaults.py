"""Sizing-calculator prefill defaults (dashboard /api/storage/site-defaults).

The #bess-site dropdown was a dead element — nothing populated it and
runBessSizing() never read it (found by the autonomous loop, 2026-08-19).
The fix links it to real per-company data via `_sizing_defaults`, whose data
preference is pinned here: a year of measured generation beats an
extrapolated partial measurement beats the design estimate — and a company
with none of those prefills NOTHING, because an invented number in a sizing
calculator feeding NPV/IRR is the same class of quiet wrongness as
`covenant_min` falling back to 0.00.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dashboard.blueprints.om import _sizing_defaults  # noqa: E402


def test_full_year_measurement_is_used_as_is():
    d = _sizing_defaults({
        "project_co": "Fairhaven Solar LLC", "system_kw_dc": 500.0,
        "sun_hours_default": 4.2, "measured_kwh": 700_000.0,
        "measured_days": 365,
    })
    assert d["annual_kwh"] == 700_000
    assert d["annual_kwh_source"] == "measured"
    assert d["system_kw_dc"] == 500.0


def test_partial_measurement_is_extrapolated_and_labeled():
    d = _sizing_defaults({
        "project_co": "X", "system_kw_dc": 500.0, "sun_hours_default": 4.2,
        "measured_kwh": 100_000.0, "measured_days": 100,
    })
    assert d["annual_kwh"] == 365_000
    assert d["annual_kwh_source"] == "extrapolated"


def test_design_estimate_when_measurement_is_too_thin():
    """< 30 days of data is noise, not a measurement — fall to the estimate."""
    d = _sizing_defaults({
        "project_co": "X", "system_kw_dc": 100.0, "sun_hours_default": 4.0,
        "measured_kwh": 5_000.0, "measured_days": 10,
    })
    assert d["annual_kwh"] == 146_000            # 100 kW x 4.0 h x 365
    assert d["annual_kwh_source"] == "estimated"


def test_no_data_prefills_nothing():
    d = _sizing_defaults({
        "project_co": "X", "system_kw_dc": None, "sun_hours_default": None,
        "measured_kwh": None, "measured_days": 0,
    })
    assert d["annual_kwh"] is None
    assert d["annual_kwh_source"] is None


def test_load_bess_sites_needs_no_escaping_helpers():
    """loadBessSites must build options via the DOM API, not innerHTML strings.

    Its first version called escAttr(), which is scoped inside the
    quick-prompts IIFE — the ReferenceError was swallowed by its own catch
    and every production load showed "failed to load sites" (caught live by
    the storage-sizing-calculator scenario, 2026-08-20). DOM construction
    needs no escaping helper, so the closure-scope trap cannot recur.
    """
    html = (Path(__file__).resolve().parents[2]
            / "dashboard" / "templates" / "dashboard.html").read_text(encoding="utf-8")
    start = html.index("async function loadBessSites")
    body = html[start:html.index("\nasync function", start + 10)]
    code = "\n".join(ln for ln in body.splitlines()
                     if not ln.strip().startswith("//"))
    assert "escAttr" not in code and "escHtml" not in code
    assert "createElement('option')" in code
