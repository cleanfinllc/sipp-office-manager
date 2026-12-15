"""Market Feed agent — ISO/utility nodal price ingestion."""
from .base_agent import BaseAgent


class MarketFeedAgent(BaseAgent):
    key = "market_feed"
    name = "Market Feed"
    script = "scripts/run_market_feed.py"

    def build_args(self, params: dict) -> list:
        return self.forward_known_flags(params)