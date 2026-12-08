"""Debt Register agent — amortization scheduler and payment tracker."""
from .base_agent import BaseAgent

class DebtRegisterAgent(BaseAgent):
    key = "debt_register"
    name = "Debt Register"
    script = "run_debt_register.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
