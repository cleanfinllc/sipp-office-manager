"""Sale-Leaseback agent — SLB schedule and ASC 842 classification."""
from .base_agent import BaseAgent

class SaleLeasebackAgent(BaseAgent):
    key = "sale_leaseback"
    name = "Sale-Leaseback"
    script = "run_sale_leaseback.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)
