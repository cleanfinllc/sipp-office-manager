"""DSCR Monitor agent — debt service coverage and covenant compliance."""
from .base_agent import BaseAgent

class DscrMonitorAgent(BaseAgent):
    key = "dscr_monitor"
    name = "DSCR/IRR/Covenant Monitor"
    script = "run_dscr_monitor.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
