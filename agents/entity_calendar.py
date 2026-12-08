"""Agent wrapper for Entity Calendar — scrapes incorp.com and drafts Gmail reminders."""
from .base_agent import BaseAgent

class EntityCalendarAgent(BaseAgent):
    key = "entity_calendar"
    name = "Entity Calendar"

    def build_args(self, params: dict) -> list[str]:
        # Forward the caller's flags. This returned [] until 2026-10-19, so on
        # the cloud path (office_manager.py run <agent> <flags>) every Run-modal
        # flag was dropped silently — the ap_checker --no-summary defect again.
        # test_dry_run_flag_parity.py checks each dashboard flag against the
        # script's own add_argument calls.
        return self.forward_known_flags(params)
