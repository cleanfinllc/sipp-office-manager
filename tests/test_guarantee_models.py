"""Unit tests for the pluggable PPA guarantee-model registry (Phase 10b)."""
import pytest

from core.finance.guarantee_models import (GUARANTEE_MODELS, GuaranteeContext,
                                           get_model)


def _ctx(**over):
    base = dict(
        guarantee={"guaranteed_value": 120_000},
        params={"guarantee_rate": 0.80},
        year_schedule={1: 120_000, 2: 119_400, 3: 118_803},
        wa_baseline={},
        start_year=2024, start_month=1,
    )
    base.update(over)
    return GuaranteeContext(**base)


class TestRegistry:
    def test_models_registered(self):
        assert "meor_weather_adjusted" in GUARANTEE_MODELS
        assert "fixed_annual_kwh" in GUARANTEE_MODELS

    def test_unknown_model_falls_back_to_fixed(self):
        assert get_model("no_such_model").name == "fixed_annual_kwh"
        assert get_model(None).name == "fixed_annual_kwh"


class TestMeorWeatherAdjusted:
    model = GUARANTEE_MODELS["meor_weather_adjusted"]

    def test_wa_month_uses_wa_times_gr(self):
        ctx = _ctx(wa_baseline={(2024, 7): 11_000})
        t = self.model.monthly_target(ctx, 2024, 7)
        assert t.basis == "weather_adjusted"
        assert t.kwh == pytest.approx(11_000 * 0.80)

    def test_missing_wa_falls_back_to_schedule_year(self):
        ctx = _ctx()
        t = self.model.monthly_target(ctx, 2025, 3)  # contract year 2
        assert t.basis == "schedule"
        assert t.kwh == pytest.approx(119_400 / 12)

    def test_schedule_clamps_past_last_year(self):
        ctx = _ctx()
        t = self.model.monthly_target(ctx, 2060, 1)  # way past year 3
        assert t.kwh == pytest.approx(118_803 / 12)

    def test_no_schedule_uses_static_value(self):
        ctx = _ctx(year_schedule={})
        t = self.model.monthly_target(ctx, 2024, 5)
        assert t.basis == "static"
        assert t.kwh == pytest.approx(120_000 / 12)

    def test_no_start_date_means_contract_year_1(self):
        ctx = _ctx(start_year=None, start_month=None)
        t = self.model.monthly_target(ctx, 2030, 6)
        assert t.kwh == pytest.approx(120_000 / 12)


class TestFixedAnnualKwh:
    model = GUARANTEE_MODELS["fixed_annual_kwh"]

    def test_ignores_wa_data(self):
        ctx = _ctx(wa_baseline={(2024, 7): 11_000})
        t = self.model.monthly_target(ctx, 2024, 7)
        assert t.basis == "schedule"
        assert t.kwh == pytest.approx(120_000 / 12)
