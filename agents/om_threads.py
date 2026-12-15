"""Agent wrapper for O&M Thread Monitor — scans vendor reply threads for quotes and completions."""
from .base_agent import BaseAgent

class OMThreadsAgent(BaseAgent):
    key = "om_threads"
    name = "O&M Thread Monitor"

    def build_args(self, params: dict) -> list[str]:
        # Forward the caller's flags. This returned [] until 2026-10-19, so on
        # the cloud path (office_manager.py run <agent> <flags>) every Run-modal
        # flag was dropped silently — the ap_checker --no-summary defect again.
        # test_dry_run_flag_parity.py checks each dashboard flag against the
        # script's own add_argument calls.
        return self.forward_known_flags(params)
