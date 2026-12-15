"""Agent wrapper for O&M Manager — weekly Excel report."""
from .base_agent import BaseAgent


class OMWeeklyAgent(BaseAgent):
    key = "om_weekly"
    name = "O&M Weekly Report"

    def build_args(self, params: dict) -> list[str]:
        """Flags derived from run-weekly-report.py (--send, --skip-qbo,
        --skip-invoice-scan, --no-email, --output, --dry-run)."""
        return self.forward_known_flags(params)
