"""Capability model for monitoring drivers.

A driver declares what it can actually serve as a ``frozenset[Capability]``
class attribute. Anything it does not declare RAISES ``CapabilityError`` with
the provider and capability named — the ``get_full_message`` precedent: a
named limitation, never silent nulls. The SolarEdge/Enphase
``get_inverter_data`` stubs that returned rows with every electrical field
``None`` are exactly the failure this replaces: a stub shaped like data.
"""
from __future__ import annotations

from enum import Enum


class Capability(Enum):
    """What a monitoring platform can serve. Names, not guesses."""

    SITE_DISCOVERY = "site_discovery"        # list_sites / discover_devices
    ENERGY_DAILY = "energy_daily"            # get_energy_production daily
    ENERGY_HOURLY = "energy_hourly"          # get_energy_production hourly / hourly CF
    INVERTER_DAILY_CF = "inverter_daily_cf"  # get_daily_cf (BinDay kWh/CF per device)
    INVERTER_TELEMETRY = "inverter_telemetry"  # get_inverter_data (electricals)
    ALERTS = "alerts"                        # get_active_alerts
    BESS = "bess"                            # get_bess_data
    REVENUE_METER = "revenue_meter"          # get_meter_energy (BinMonth Diff)
    EXPECTED_ENERGY = "expected_energy"      # modeled/expected + insolation series


class CapabilityError(NotImplementedError):
    """A driver was asked for something its platform cannot express.

    Subclasses NotImplementedError so existing ``except NotImplementedError``
    handlers (e.g. run_storage_monitor's get_bess_data probe) keep working.
    """

    def __init__(self, provider: str, capability: Capability, detail: str = ""):
        self.provider = provider
        self.capability = capability
        msg = f"{provider} cannot serve {capability.name}"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)
