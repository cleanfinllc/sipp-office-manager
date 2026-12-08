"""BESS Sizing Calculator agent — interactive sizing tool."""
from .base_agent import BaseAgent

class BessSizingAgent(BaseAgent):
    key = "bess_sizing"
    name = "BESS Sizing Calculator"
    script = "run_bess_sizing.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
