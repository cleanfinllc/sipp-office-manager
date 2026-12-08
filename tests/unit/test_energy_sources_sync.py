"""Equipment-map sync planning — pure logic, no DB.

Expectations derive from the plan-building function's INPUTS, never from
tenant literals, so the test is valid against both a real tenant and the
sanitized template (the repo's config rule).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "sync_energy_sources", REPO_ROOT / "scripts" / "sync_energy_sources.py")
_mod = importlib.util.module_from_spec(_spec)
sys.modules["sync_energy_sources"] = _mod
_spec.loader.exec_module(_mod)
build_plan = _mod.build_plan


def _sites():
    return [
        {"id": "s1", "entity_id": "e1", "display_name": "Alpha Yard",
         "monitoring_system_name": "Alpha - Yard", "system_kw_dc": 100.0,
         "latitude": 37.0, "longitude": -121.0},
        {"id": "s2", "entity_id": "e1", "display_name": "Alpha Park",
         "monitoring_system_name": "Alpha - Park", "system_kw_dc": 50.0,
         "latitude": 37.1, "longitude": -121.1},
        {"id": "s3", "entity_id": "e2", "display_name": "Resi Fleet",
         "monitoring_system_name": None, "system_kw_dc": 5.0,
         "latitude": 33.0, "longitude": -117.0},
    ]


def _entities():
    return [
        {"id": "e1", "legal_name": "Alpha LLC", "monitoring_provider": "alsoenergy"},
        {"id": "e2", "legal_name": "Resi Co", "monitoring_provider": "enphase",
         "storage": {"provider": "tesla"}},
    ]


def _energy():
    return {
        "defaults": {"credential_refs": {
            "alsoenergy": "alsoenergy/main", "enphase": "enphase/main",
            "tesla": "tesla/main", "sma": "sma/main"}},
        "bindings": [],
        "site_timezones": {"s2": "America/Chicago"},
    }


def test_physical_sites_are_site_grain_not_entity_grain():
    """One entity with two physical sites yields TWO rows — the whole reason
    physical_sites exists (site_registry is one row per entity)."""
    phys, _, warnings = build_plan(_sites(), _entities(), _energy())
    alpha = [p for p in phys if p["project_co"] == "Alpha LLC"]
    assert len(alpha) == 2
    assert not warnings


def test_default_binding_derives_from_entity_provider():
    _, bindings, _ = build_plan(_sites(), _entities(), _energy())
    by_site = {}
    for b in bindings:
        by_site.setdefault(b["site_config_id"], []).append(b)
    assert [b["provider"] for b in by_site["s1"]] == ["alsoenergy"]
    assert by_site["s1"][0]["priority"] == 1
    assert by_site["s1"][0]["role"] == "primary"
    assert by_site["s1"][0]["credential_ref"] == "alsoenergy/main"


def test_single_site_storage_entity_gets_bess_binding():
    _, bindings, _ = build_plan(_sites(), _entities(), _energy())
    s3 = [b for b in bindings if b["site_config_id"] == "s3"]
    assert {b["provider"] for b in s3} == {"enphase", "tesla"}


def test_multi_site_storage_entity_warns_instead_of_guessing():
    """Which of several sites carries the battery is not the sync's call."""
    entities = _entities()
    entities[0]["storage"] = {"provider": "tesla"}   # Alpha has 2 sites
    _, bindings, warnings = build_plan(_sites(), entities, _energy())
    alpha_tesla = [b for b in bindings
                   if b["provider"] == "tesla"
                   and b["site_config_id"] in ("s1", "s2")]
    assert alpha_tesla == []
    assert any("multiple sites" in w for w in warnings)


def test_timezone_override_applies_and_default_fills():
    phys, _, _ = build_plan(_sites(), _entities(), _energy())
    tz = {p["site_config_id"]: p["timezone"] for p in phys}
    assert tz["s2"] == "America/Chicago"
    assert tz["s1"] == _mod.DEFAULT_TZ


def test_extra_binding_adds_second_feed():
    """A crosscheck binding (the Harborview SMA case) rides alongside the
    derived primary — two feeds, distinct priorities."""
    energy = _energy()
    energy["bindings"] = [{"site": "s1", "provider": "sma",
                           "external_site_id": "plant-9",
                           "priority": 2, "role": "crosscheck"}]
    _, bindings, _ = build_plan(_sites(), _entities(), energy)
    s1 = sorted((b for b in bindings if b["site_config_id"] == "s1"),
                key=lambda b: b["priority"])
    assert [(b["provider"], b["priority"], b["role"]) for b in s1] == [
        ("alsoenergy", 1, "primary"), ("sma", 2, "crosscheck")]
    assert s1[1]["external_site_id"] == "plant-9"
    assert s1[1]["credential_ref"] == "sma/main"


def test_change_me_binding_is_ignored():
    """The tracked template ships a CHANGE_ME placeholder binding; it must
    never reach the plan."""
    energy = _energy()
    energy["bindings"] = [{"site": "s1", "provider": "CHANGE_ME",
                           "external_site_id": "CHANGE_ME"}]
    _, bindings, _ = build_plan(_sites(), _entities(), energy)
    assert all(b["provider"] != "CHANGE_ME" for b in bindings)


def test_unknown_entity_site_is_skipped_with_warning():
    sites = _sites() + [{"id": "s9", "entity_id": "ghost",
                         "display_name": "Ghost"}]
    phys, _, warnings = build_plan(sites, _entities(), _energy())
    assert all(p["site_config_id"] != "s9" for p in phys)
    assert any("s9" in w for w in warnings)


def test_provider_none_yields_no_binding():
    entities = [{"id": "e1", "legal_name": "Alpha LLC",
                 "monitoring_provider": "none"}]
    sites = [s for s in _sites() if s["entity_id"] == "e1"]
    _, bindings, _ = build_plan(sites, entities, _energy())
    assert bindings == []
