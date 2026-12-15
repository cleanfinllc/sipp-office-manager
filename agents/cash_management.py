"""Agent wrapper for Monthly Cash Management and Reconciliation."""
from .base_agent import BaseAgent


class CashManagementAgent(BaseAgent):
    key = "cash_management"
    name = "Cash Management"

    def build_args(self, params: dict) -> list[str]:
        """Flags derived from run-cash-management.py (--month, --manual,
        --skip-balances, --send, --no-email, --dry-run)."""
        return self.forward_known_flags(params)
