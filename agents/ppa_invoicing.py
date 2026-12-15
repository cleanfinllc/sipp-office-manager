"""Agent wrapper for PPA Invoicing pipeline."""
import os
from .base_agent import BaseAgent

class PPAInvoicingAgent(BaseAgent):
    key = "ppa_invoicing"
    name = "PPA Invoicing"

    def build_args(self, params: dict) -> list[str]:
        """
        Supported params:
          --month YYYY-MM         : specific billing month (default: previous month)
          --no-email              : skip email step
          --skip-archive          : skip J: drive archive

        ``--llc``, ``--send``, ``--step`` and ``--rescan`` were emitted here but
        ``run-pipeline.py`` defines none of them, so any caller passing one got
        argparse exit 2. No caller did (the dashboard offers only month, dry_run,
        no_email and skip_archive).
        """
        return self.forward_known_flags(params)

    @staticmethod
    def _on_cloud_run() -> bool:
        return bool(os.getenv("K_SERVICE") or os.getenv("K_JOB") or os.getenv("CLOUD_RUN")
                    or os.getenv("CLOUD_PLATFORM"))
