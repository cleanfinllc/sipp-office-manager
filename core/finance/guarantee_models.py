"""
Pluggable PPA production-guarantee models (Phase 10b).

Each PPA's guarantee references a named *guarantee model* — the structure that
defines how the compliance target is computed for a measurement window. Rows in
om.ppa_production_guarantees carry `guarantee_model` (registry key) plus
`model_params` (JSONB), and optionally a per-contract-year value table in
om.guarantee_schedule (e.g. an executed MEOR exhibit table).

Registered models:

  meor_weather_adjusted  — "MEOR-Guarantee" (PPA Exhibit 5 template):
        MEOR = FEO x (MGHI/FGHI) x GR. For each month with a weather-adjusted
        expected value (om.weather_adjusted_baseline, sourced from PowerTrack's
        PV model), target_month = wa_expected_kwh x guarantee_rate. Months
        without WA data fall back to the contract-year schedule value / 12
        (or guaranteed_value / 12). params: {"guarantee_rate": 0.80,
        "trueup_period_years": 3, "remedy": "reduced_savings"}.

  fixed_annual_kwh       — flat annual kWh guarantee, no weather adjustment.
        target_month = year_value / 12 from the schedule (or guaranteed_value).

Adding a new mechanism (availability %, PR floor, savings guarantee, ...):
subclass GuaranteeModel, implement monthly_target(), register in
GUARANTEE_MODELS.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class GuaranteeContext:
    """Everything a model may need to price one month's target."""
    guarantee: dict                                  # ppa_production_guarantees row
    params: dict                                     # model_params (never None)
    year_schedule: dict[int, float]                  # contract_year -> guaranteed kWh
    wa_baseline: dict[tuple[int, int], float]        # (year, month) -> WA expected kWh
    start_year: int | None                           # contract start (for contract-year calc)
    start_month: int | None


@dataclass
class MonthlyTarget:
    kwh: float
    basis: str          # 'weather_adjusted' | 'schedule' | 'static'


class GuaranteeModel:
    """Base class. Subclasses compute the guarantee target for one month."""
    name = "base"
    display_name = "Base"

    def monthly_target(self, ctx: GuaranteeContext, year: int, month: int) -> MonthlyTarget:
        raise NotImplementedError

    # shared helpers ----------------------------------------------------------
    @staticmethod
    def _contract_year(ctx: GuaranteeContext, year: int, month: int) -> int:
        if not ctx.start_year:
            return 1
        months = (year - ctx.start_year) * 12 + (month - (ctx.start_month or 1))
        return max(months // 12 + 1, 1)

    def _schedule_month(self, ctx: GuaranteeContext, year: int, month: int) -> MonthlyTarget:
        cy = self._contract_year(ctx, year, month)
        if ctx.year_schedule:
            # clamp to last scheduled year (tables end at year 25)
            val = ctx.year_schedule.get(cy) or ctx.year_schedule[max(ctx.year_schedule)]
            return MonthlyTarget(val / 12.0, "schedule")
        return MonthlyTarget((ctx.guarantee.get("guaranteed_value") or 0) / 12.0, "static")


class MeorWeatherAdjustedModel(GuaranteeModel):
    """MEOR-Guarantee: MEOR = FEO x (MGHI/FGHI) x GR, per the PPA
    Exhibit 5 template (Entity 2, Entity 3, Entity 7, Entity 8).

    The weather-adjusted baseline (PowerTrack PV model expected energy, which
    already embodies FEO x measured/forecast irradiance) is multiplied by the
    contractual Guarantee Rate. Months without WA data fall back to the
    executed/modeled contract-year MEOR table.
    """
    name = "meor_weather_adjusted"
    display_name = "MEOR-Guarantee (weather-adjusted)"

    def monthly_target(self, ctx: GuaranteeContext, year: int, month: int) -> MonthlyTarget:
        wa = ctx.wa_baseline.get((year, month))
        if wa is not None:
            gr = ctx.params.get("guarantee_rate") or 1.0
            return MonthlyTarget(wa * gr, "weather_adjusted")
        return self._schedule_month(ctx, year, month)


class FixedAnnualKwhModel(GuaranteeModel):
    """Flat annual kWh guarantee — no weather adjustment."""
    name = "fixed_annual_kwh"
    display_name = "Fixed annual kWh"

    def monthly_target(self, ctx: GuaranteeContext, year: int, month: int) -> MonthlyTarget:
        return self._schedule_month(ctx, year, month)


GUARANTEE_MODELS: dict[str, GuaranteeModel] = {
    m.name: m() for m in (MeorWeatherAdjustedModel, FixedAnnualKwhModel)
}


def get_model(name: str | None) -> GuaranteeModel:
    return GUARANTEE_MODELS.get(name or "", GUARANTEE_MODELS["fixed_annual_kwh"])
