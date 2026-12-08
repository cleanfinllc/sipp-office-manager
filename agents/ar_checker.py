"""Agent wrapper for AR Checker — PPA invoice reconciliation."""
from core.script_flags import norm

from .base_agent import BaseAgent


class ARCheckerAgent(BaseAgent):
    key = "ar_checker"
    name = "AR Checker"

    def build_args(self, params: dict) -> list[str]:
        """Flags are DERIVED from run-ar-check.py's argparse.

        ``--months`` and ``--year`` are a mutually exclusive group in the
        script. An explicit ``--year`` wins over ``--months`` (the Run modal
        used to always carry a months value) and over the config's default
        ``--months 3``.
        """
        params = dict(params or {})
        if any(norm(k) == "year" and v not in (None, False, "", "false") for k, v in params.items()):
            params = {k: v for k, v in params.items() if norm(k) != "months"}
        forwarded = self.forward_known_flags(params)
        if "--months" in forwarded or "--year" in forwarded:
            return forwarded
        return self.config.get("default_args", ["--months", "3"]).copy() + forwarded
