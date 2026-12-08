"""Tax Equity agent — partnership flip engine."""
from .base_agent import BaseAgent

class TaxEquityAgent(BaseAgent):
    key = "tax_equity"
    name = "Tax Equity Partnership Flip"
    script = "run_tax_equity.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
