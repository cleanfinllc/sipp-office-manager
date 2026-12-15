"""Lender Packager agent — compliance report generation."""
from .base_agent import BaseAgent

class LenderPackagerAgent(BaseAgent):
    key = "lender_packager"
    name = "Lender Report Packager"
    script = "run_lender_packager.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
