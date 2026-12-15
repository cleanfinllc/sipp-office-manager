"""Agent wrapper for AP Checker — accounts payable invoice processing."""
from .base_agent import BaseAgent


class APCheckerAgent(BaseAgent):
    key = "ap_checker"
    name = "AP Checker"

    def build_args(self, params: dict) -> list[str]:
        """Flags are DERIVED from run-ap-checker.py's argparse
        (``forward_known_flags``), so every Run-modal flag reaches it.

        ``--no-email`` (the house convention) maps onto ``--no-summary`` via
        ``BaseAgent.FLAG_ALIASES``. ``--reparse-invoice`` is ``type=int`` in the
        script and is validated as one.
        """
        return self.config.get("default_args", []).copy() + self.forward_known_flags(params)
