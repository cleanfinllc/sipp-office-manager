"""Storage Monitor agent — daily BESS asset monitoring."""
from .base_agent import BaseAgent

class StorageMonitorAgent(BaseAgent):
    key = "storage_monitor"
    name = "Storage Monitor"
    script = "scripts/run_storage_monitor.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
