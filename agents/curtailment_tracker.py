"""Curtailment Tracker agent — curtailment & deemed-generation invoicing."""
from .base_agent import BaseAgent


class CurtailmentTrackerAgent(BaseAgent):
    key = "curtailment_tracker"
    name = "Curtailment Tracker"
    script = "scripts/run_curtailment_tracker.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)