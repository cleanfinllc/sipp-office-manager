"""Meter True-Up agent — data-logger vs revenue-grade meter reconciliation."""
from .base_agent import BaseAgent


class MeterTrueupAgent(BaseAgent):
    key = "meter_trueup"
    name = "Meter True-Up"
    script = "scripts/fetch_meter_readings.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)