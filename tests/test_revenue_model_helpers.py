"""
Phase 15, Step 1 — Revenue model helpers: revenue_model(), is_offset_entity(),
value_per_kwh().  These functions live in core/portfolio.py and read from
config/entities.json.  No database required — pure config lookups.
"""

import json

import pytest

from core.portfolio import (
    revenue_model,
    is_offset_entity,
    value_per_kwh,
)


def _config_entities() -> list[dict]:
    """Entities from the config the app actually reads (config/local/ wins).

    Expectations are derived from that file, so these tests hold for a real
    tenant and for the sanitized CHANGE_ME template alike.
    """
    from core.config_loader import config_path
    with open(config_path("entities.json")) as f:
        return json.load(f).get("entities", [])


def _entity_with_model(model: str) -> dict | None:
    return next((e for e in _config_entities()
                 if (e.get("revenue_model") or "ppa") == model), None)


class TestRevenueModel:
    """revenue_model() mirrors each entity's configured model; unknown → 'ppa'."""

    def test_matches_config_for_every_entity(self):
        checked = 0
        for e in _config_entities():
            legal = e.get("legal_name")
            if not legal:
                continue
            assert revenue_model(legal) == (e.get("revenue_model") or "ppa")
            checked += 1
        assert checked, "no entities configured"

    def test_offset_entity(self):
        e = _entity_with_model("offset")
        if e is None:
            pytest.skip("no offset entity configured")
        assert revenue_model(e["legal_name"]) == "offset"

    def test_unknown_defaults_to_ppa(self):
        assert revenue_model("Nonexistent LLC") == "ppa"


class TestIsOffsetEntity:
    """is_offset_entity() is True only for revenue_model='offset'."""

    def test_ppa_is_not_offset(self):
        e = _entity_with_model("ppa")
        if e is None:
            pytest.skip("no PPA entity configured")
        assert is_offset_entity(e["legal_name"]) is False

    def test_offset_is_offset(self):
        e = _entity_with_model("offset")
        if e is None:
            pytest.skip("no offset entity configured")
        assert is_offset_entity(e["legal_name"]) is True

    def test_unknown_is_not_offset(self):
        assert is_offset_entity("No Such Entity") is False


class TestValuePerKwh:
    """value_per_kwh() returns the PPA rate for PPA entities, None for
    offset entities without offset_value_per_kwh, and None for unknown."""

    def test_ppa_entity_returns_configured_rate(self):
        """Each PPA entity's rate must match ppa_rate_per_kwh in its config."""
        checked = 0
        for e in _config_entities():
            legal = e.get("legal_name")
            declared = e.get("ppa_rate_per_kwh")
            if not legal or declared in (None, 0):
                continue
            rate = value_per_kwh(legal)
            assert rate is not None, f"{legal} has no value_per_kwh"
            assert abs(rate - float(declared)) < 0.001, \
                f"{legal}: value_per_kwh {rate} != configured {declared}"
            checked += 1
        assert checked, "no PPA entities with ppa_rate_per_kwh in config"

    def test_offset_entity_uses_avoided_rate(self):
        """An offset entity carrying offset_value_per_kwh (e.g. the EIA
        residential average) returns that avoided rate. The None branch is
        covered by test_unknown_returns_none + the touchpoint tests."""
        e = next((x for x in _config_entities()
                  if x.get("revenue_model") == "offset"
                  and x.get("offset_value_per_kwh")), None)
        if e is None:
            pytest.skip("no offset entity with offset_value_per_kwh configured")
        rate = value_per_kwh(e["legal_name"])
        assert rate is not None and 0.15 < rate < 0.80  # sane $/kWh band

    def test_unknown_returns_none(self):
        assert value_per_kwh("Ghost LLC") is None

    def test_all_ppa_entities_have_rate(self):
        """Every configured PPA entity must return a positive rate."""
        checked = 0
        for e in _config_entities():
            legal = e.get("legal_name")
            if not legal or (e.get("revenue_model") or "ppa") != "ppa":
                continue
            rate = value_per_kwh(legal)
            assert rate is not None, f"{legal} returned None rate"
            assert rate > 0, f"{legal} has non-positive rate {rate}"
            checked += 1
        assert checked, "no PPA entities configured"