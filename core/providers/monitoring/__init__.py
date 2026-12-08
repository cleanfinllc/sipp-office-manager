"""Monitoring provider — multi-OEM inverter/BESS data collection."""
from core.providers.monitoring.factory import get_monitoring_provider

# Auto-register all known adapters so get_monitoring_provider() can find them.
# Every adapter module in this package must be imported here — solaredge was
# fully written and unreachable for months because this list omitted it.
from core.providers.monitoring import enphase as _enphase        # noqa: F401
from core.providers.monitoring import tesla as _tesla            # noqa: F401
from core.providers.monitoring import solaredge as _solaredge    # noqa: F401
from core.providers.monitoring import alsoenergy as _alsoenergy  # noqa: F401

__all__ = ["get_monitoring_provider"]
