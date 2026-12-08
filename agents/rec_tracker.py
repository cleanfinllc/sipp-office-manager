"""G2 — Environmental Asset & Tax Tracker (REC / SREC / ITC / MACRS) agent.

Refreshes MACRS depreciation schedules and REC/SREC issuance estimates from
config/incentives.json. Runs monthly.
"""
from .base_agent import BaseAgent


class RecTrackerAgent(BaseAgent):
    key = "rec_tracker"
    name = "REC / Tax Tracker"
    script = "scripts/run_rec_tracker.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
