"""C4 — Preventive-Maintenance Scheduler agent.

Generates due pm_work_orders from pm_templates × assets and closes them out
from field/thread signals. Runs daily.
"""
from .base_agent import BaseAgent


class PmSchedulerAgent(BaseAgent):
    key = "pm_scheduler"
    name = "PM Scheduler"
    script = "scripts/run_pm_scheduler.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
