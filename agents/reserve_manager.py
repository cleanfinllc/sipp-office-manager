"""Reserve Manager agent — DSRA and maintenance reserve tracking."""
from .base_agent import BaseAgent

class ReserveManagerAgent(BaseAgent):
    key = "reserve_manager"
    name = "Reserve Manager"
    script = "run_reserve_manager.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
