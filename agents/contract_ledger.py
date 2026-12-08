"""G1 — Unified Contract & Obligation Ledger agent.

Syncs contract critical dates and drafts upcoming-obligation reminders
(reusing the entity-calendar reminder pattern). Runs daily.
"""
from .base_agent import BaseAgent


class ContractLedgerAgent(BaseAgent):
    key = "contract_ledger"
    name = "Contract Ledger"
    script = "scripts/run_contract_ledger.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
