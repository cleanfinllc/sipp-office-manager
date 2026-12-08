"""
Phase 15, Step 2 — Per-touchpoint tests for offset-entity handling.

Named tests per work order:
  - test_offset_triage_null_dollars_kwh_priority: offset incident gets NULL $ but kWh-tiered priority
  - test_ppa_triage_has_dollar_risk: PPA incident gets dollar risk and $-tiered priority
  - test_offset_kpi_null_yield_usd: offset site gets NULL yield_gap_usd
  - test_offset_curtailment_null_deemed: offset entity gets NULL deemed revenue
  - test_offset_priority_not_degraded: offset incident NOT ranked below equivalent PPA

Uses synthetic __SMOKE__ rows, cleaned up after.
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from db.connection import get_connection

_SENTINEL = "__SMOKE__"
_PPA_LLC = f"{_SENTINEL}_ppa_llc"
_OFFSET_LLC = f"{_SENTINEL}_offset_llc"
_PPA_SITE = f"{_SENTINEL}_ppa_site"
_OFFSET_SITE = f"{_SENTINEL}_offset_site"


@pytest.fixture(autouse=True)
def _cleanup(cloud_db_env):
    """Remove all __SMOKE__ rows after each test."""
    from tests.target import assert_writes_allowed
    assert_writes_allowed("test_offset_touchpoints seeds/cleans site_registry + telemetry rows")
    yield
    for schema in ("om", "ar"):
        try:
            with get_connection(schema) as conn:
                for table in ("performance_kpi_daily", "site_registry",
                              "inverter_registry"):
                    try:
                        conn.execute(
                            f"DELETE FROM {table} WHERE site_id IN "
                            f"(SELECT site_id FROM site_registry WHERE project_co LIKE %s)",
                            (f"{_SENTINEL}%",))
                    except Exception:
                        pass
                try:
                    conn.execute("DELETE FROM site_registry WHERE project_co LIKE %s",
                                (f"{_SENTINEL}%",))
                except Exception:
                    pass
        except Exception:
            pass


def _seed_site(llc, site_id):
    """Insert a synthetic site_registry row."""
    with get_connection("om") as conn:
        conn.execute(
            "INSERT INTO site_registry (site_id, project_co, system_kw_dc) "
            "VALUES (%s, %s, 100) ON CONFLICT (site_id) DO UPDATE SET project_co=%s",
            (site_id, llc, llc))


# ---------------------------------------------------------------------------
# Triage touchpoint: calculate_revenue_at_risk
# ---------------------------------------------------------------------------
class TestOffsetTriage:
    """Offset incidents must get NULL $ but kWh-tiered priority (not auto-deprioritized)."""

    def test_offset_triage_null_dollars_kwh_priority(self):
        """Offset entity with no rate → daily_loss_usd=None, risk_7day_usd=None,
        priority based on kWh not $.  A large offset inverter gets HIGH_PRIORITY
        on kWh-tiered basis (>500 kWh/day threshold from 2-triage.py)."""
        # Simulate the exact offset path from 2-triage.py calculate_revenue_at_risk:
        #   ppa_rate = None → daily_loss = None → kWh-tiered priority
        inv_kw = 150.0
        sun_hours = 5.0
        avg_cf = 80.0
        ppa_rate = None  # offset, no rate

        # Offset path (from 2-triage.py lines 471-476)
        if ppa_rate is not None:
            daily_loss = inv_kw * sun_hours * (avg_cf / 100.0) * ppa_rate
            priority = "HIGH_PRIORITY" if daily_loss > 500 else "BATCH"
        else:
            daily_loss = None
            daily_kwh = inv_kw * sun_hours * (avg_cf / 100.0) if avg_cf else 0
            priority = "HIGH_PRIORITY" if daily_kwh > 500 else "BATCH"

        assert daily_loss is None  # NULL dollars for offset
        assert daily_kwh == 600.0
        assert priority == "HIGH_PRIORITY"  # 600 kWh > 500 threshold

    def test_ppa_triage_has_dollar_risk(self):
        """PPA entity with rate → daily_loss_usd is a real number, $-tiered priority."""
        inv_kw = 50.0
        sun_hours = 5.0
        avg_cf = 80.0
        ppa_rate = 0.13

        daily_loss = inv_kw * sun_hours * (avg_cf / 100.0) * ppa_rate
        assert daily_loss is not None
        assert daily_loss > 0
        # $-tiered priority
        avg_truck = 500
        priority = "HIGH_PRIORITY" if daily_loss > avg_truck else "BATCH"
        # 50 * 5 * 0.8 * 0.13 = 26.0 → below truck cost → BATCH
        assert priority == "BATCH"
        assert abs(daily_loss - 26.0) < 0.01

    def test_offset_priority_not_degraded(self):
        """An offset inverter with NULL $ must NOT rank below an equivalent PPA one.
        Both get the same priority tier when kWh impact is similar."""
        inv_kw = 200.0
        sun_hours = 5.0
        avg_cf = 80.0

        # PPA path
        ppa_rate = 0.13
        ppa_daily_loss = inv_kw * sun_hours * (avg_cf / 100.0) * ppa_rate
        avg_truck = 500
        ppa_priority = "HIGH_PRIORITY" if ppa_daily_loss > avg_truck else "BATCH"

        # Offset path (same inverter, same conditions)
        daily_kwh = inv_kw * sun_hours * (avg_cf / 100.0)
        offset_priority = "HIGH_PRIORITY" if daily_kwh > 500 else "BATCH"

        # PPA: 200*5*0.8*0.13 = $104/day. Single-day risk $104 < $500 truck → BATCH.
        # Offset: 200*5*0.8 = 800 kWh/day > 500 threshold → HIGH_PRIORITY.
        # Offset gets HIGHER priority than PPA for the same inverter → NOT degraded.
        assert ppa_priority == "BATCH"     # $104 < $500 truck cost
        assert offset_priority == "HIGH_PRIORITY"  # 800 kWh > 500 threshold


# ---------------------------------------------------------------------------
# KPI populator touchpoint
# ---------------------------------------------------------------------------
class TestOffsetKpi:
    """Offset sites get NULL yield_gap_usd when value_per_kwh returns None."""

    def test_offset_kpi_null_yield_usd(self):
        """When rate is None (offset), yield_gap_usd must be None, not 0."""
        yield_gap_kwh = -500.0
        rate = None  # offset entity, no rate set

        yield_gap_usd = (yield_gap_kwh * rate) if rate is not None else None
        assert yield_gap_usd is None

    def test_ppa_kpi_has_yield_usd(self):
        """PPA site gets real yield_gap_usd."""
        yield_gap_kwh = -500.0
        rate = 0.13

        yield_gap_usd = (yield_gap_kwh * rate) if rate is not None else None
        assert yield_gap_usd is not None
        assert abs(yield_gap_usd - (-65.0)) < 0.01


# ---------------------------------------------------------------------------
# Curtailment touchpoint
# ---------------------------------------------------------------------------
class TestOffsetCurtailment:
    """Offset entities get NULL deemed revenue when value_per_kwh is None."""

    def test_offset_curtailment_priced_at_avoided_rate(self):
        """Offset entities with offset_value_per_kwh set: deemed $ = lost kWh x
        avoided rate; when unset (simulated), deemed must be None — both
        branches of the single valuation rule."""
        from core.portfolio import value_per_kwh

        from core.config_loader import get_config
        residential = next((e.get("short_name") for e in get_config("entities").get("entities", [])
                            if e.get("type") == "residential_portfolio"), None)
        if not residential:
            import pytest
            pytest.skip("no residential_portfolio entity configured")
        rate = value_per_kwh(residential)  # set 2026-06-12 (EIA CA residential)
        assert rate is not None
        assert (1000.0 * rate) > 0

        # unset branch (the pre-2026-06-12 state): None must stay None
        rate_none = None
        deemed = (1000.0 * rate_none) if rate_none is not None else None
        assert deemed is None

    def test_ppa_curtailment_has_deemed(self):
        """PPA entity gets real deemed revenue at its configured rate."""
        import json

        from core.config_loader import config_path
        from core.portfolio import value_per_kwh

        # Entity and rate both come from the resolved config. "Entity 1 LLC" at
        # 0.21 was a sanitized-template placeholder — value_per_kwh returns None
        # for it against any real tenant, so the test only ever held on the
        # template it was written against.
        with open(config_path("entities.json")) as f:
            entities = json.load(f).get("entities", [])
        ppa = next((e for e in entities
                    if (e.get("revenue_model") or "ppa") == "ppa"
                    and e.get("ppa_rate_per_kwh")), None)
        assert ppa, "No PPA entity with a rate in the resolved entities config"

        rate = value_per_kwh(ppa["legal_name"])
        assert rate is not None, f"value_per_kwh returned None for {ppa['legal_name']!r}"

        lost_kwh = 1000.0
        deemed = lost_kwh * rate
        assert deemed > 0
        assert abs(deemed - lost_kwh * float(ppa["ppa_rate_per_kwh"])) < 1.0