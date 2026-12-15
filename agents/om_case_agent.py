"""Agent wrapper for the O&M case agent (8-case-agent.py).

Without this class ``office_manager.py run om_case_agent`` — what the
``sipp-om-case-poll`` schedule and the dashboard's Ask agent execute in the
cloud — found no agent under that key and treated "om_case_agent" as a
natural-language request for the router. The poll never ran the case agent.
"""
from .base_agent import BaseAgent


class OMCaseAgent(BaseAgent):
    key = "om_case_agent"
    name = "O&M Case Agent"

    def build_args(self, params: dict) -> list[str]:
        # Derived from the script's own argparse (core/script_flags.py): a bare
        # run (the 15-minute poll) passes nothing and the script polls mail; the
        # dashboard passes --incident/--trigger/--trigger-key.
        return self.forward_known_flags(params)
