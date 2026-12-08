"""Crosscheck runner — pure logic, no live feeds or DB writes.

classify() and site_feed_pairs() are pure/pluggable (the runner imports the
resolver at call time, so monkeypatching all_bindings controls the input);
the live fetch + upsert path in run() is exercised by running the script
against the real DB (same validation style as sync_energy_sources).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "crosscheck_feeds", REPO_ROOT / "scripts" / "crosscheck_feeds.py")
_mod = importlib.util.module_from_spec(_spec)
sys.modules["crosscheck_feeds"] = _mod
_spec.loader.exec_module(_mod)

classify = _mod.classify


# ── classify() ───────────────────────────────────────────────────────────────

def test_both_unknown_nothing_to_compare():
    assert classify(None, None) is None


def test_coverage_gap_when_only_primary_known():
    row = classify(120.5, None)
    assert row is not None and row["discrepancy_class"] == "coverage_gap"
    assert row["primary_kwh"] == 120.5 and row["secondary_kwh"] is None
    assert row["delta_pct"] is None


def test_coverage_gap_when_only_secondary_known():
    row = classify(None, 90.0)
    assert row["discrepancy_class"] == "coverage_gap"
    assert row["secondary_kwh"] == 90.0


def test_within_tolerance_no_row():
    assert classify(100.0, 105.0) is None   # +5%
    assert classify(100.0, 95.0) is None    # -5%


def test_value_delta_beyond_tolerance():
    row = classify(100.0, 130.0)
    assert row["discrepancy_class"] == "value_delta"
    assert row["delta_pct"] == 30.0


def test_tolerance_parameter_respected():
    assert classify(100.0, 120.0, tolerance_pct=25.0) is None
    assert classify(100.0, 120.0,
                    tolerance_pct=10.0)["discrepancy_class"] == "value_delta"


def test_both_zero_is_consistent():
    assert classify(0.0, 0.0) is None


def test_primary_zero_secondary_positive_is_value_delta():
    row = classify(0.0, 500.0)
    assert row is not None and row["discrepancy_class"] == "value_delta"
    assert row["delta_pct"] is None          # denominator zero — no pct


# ── site_feed_pairs() ────────────────────────────────────────────────────────

def _binding(phys, provider, priority, role):
    from core.providers.monitoring.resolver import SiteBinding
    return SiteBinding(physical_site_id=phys, site_name=f"S{phys}",
                       project_co="LLC", provider=provider,
                       external_site_id="1", credential_ref=None,
                       priority=priority, role=role, active=True,
                       timezone=None)


def test_site_feed_pairs_only_sites_with_crosscheck(monkeypatch):
    import core.providers.monitoring.resolver as resolver
    monkeypatch.setattr(resolver, "all_bindings", lambda active_only=True: [
        _binding(1, "alsoenergy", 1, "primary"),
        _binding(1, "solaredge", 2, "crosscheck"),
        _binding(2, "enphase", 1, "primary"),      # no crosscheck -> excluded
    ])
    pairs = _mod.site_feed_pairs()
    assert len(pairs) == 1
    primary, secondary = pairs[0]
    assert primary.provider == "alsoenergy"
    assert secondary.provider == "solaredge"
    assert primary.priority < secondary.priority


def test_site_feed_pairs_primary_is_lowest_priority(monkeypatch):
    import core.providers.monitoring.resolver as resolver
    monkeypatch.setattr(resolver, "all_bindings", lambda active_only=True: [
        _binding(1, "tesla", 2, "primary"),          # storage primary
        _binding(1, "alsoenergy", 1, "primary"),     # solar primary
        _binding(1, "solaredge", 3, "crosscheck"),
    ])
    pairs = _mod.site_feed_pairs()
    primary, secondary = pairs[0]
    assert primary.provider == "alsoenergy"          # priority 1 wins
    assert secondary.provider == "solaredge"
