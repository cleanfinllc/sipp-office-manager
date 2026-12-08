"""Abstract base class for monitoring (inverter/BESS) data providers.

Supports multi-OEM data collection: AlsoEnergy, SolarEdge, Enphase, etc.
Each provider normalises site-level telemetry into a common schema for
the storage registry and O&M modules.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, date

from core.providers.monitoring.capabilities import Capability, CapabilityError


class MonitoringProvider(ABC):
    """Uniform interface for retrieving inverter and BESS monitoring data.

    All methods return plain dicts/lists (JSON-serialisable) so they can
    be cached, stored in DB, or returned via the dashboard API without
    further transformation.

    Each driver declares ``capabilities`` — what its platform can actually
    serve. Anything undeclared raises :class:`CapabilityError` (a named
    limitation, the ``get_full_message`` precedent) rather than returning
    data-shaped nulls. Callers that need to branch should check
    ``Capability.X in provider.capabilities`` up front.
    """

    #: What this platform can serve. Drivers MUST override; empty means
    #: "declares nothing" and every capability-gated call raises.
    capabilities: frozenset[Capability] = frozenset()

    # ── Provider metadata ───────────────────────────────────────────────────

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Return the OEM name (e.g. 'alsoenergy', 'solaredge', 'enphase')."""

    def _require(self, capability: Capability, detail: str = "") -> None:
        """Raise CapabilityError unless this driver declares *capability*."""
        if capability not in self.capabilities:
            raise CapabilityError(self.provider_name, capability, detail)

    # ── Site-level operations ───────────────────────────────────────────────

    @abstractmethod
    def list_sites(self) -> list[dict]:
        """Return all sites/assets managed by this provider.

        Returns:
            List of dicts with keys:
                site_id (str), name (str), capacity_kw (float|None),
                lat (float|None), lon (float|None),
                timezone (str), status (str)
        """

    @abstractmethod
    def get_site_status(self, site_id: str) -> dict:
        """Return current operational status for a site.

        Returns:
            Dict with keys:
                site_id, status (online|offline|degraded|commissioning),
                last_communication (ISO timestamp),
                current_power_kw (float|None),
                today_energy_kwh (float|None)
        """

    # ── Time-series data ───────────────────────────────────────────────────

    @abstractmethod
    def get_energy_production(
        self,
        site_id: str,
        start: date,
        end: date,
        granularity: str = "daily",
    ) -> list[dict]:
        """Retrieve energy production time-series for a site.

        Args:
            site_id: Provider-specific site identifier.
            start: Start date (inclusive).
            end: End date (inclusive).
            granularity: 'daily', 'hourly', or '15min'.

        Returns:
            List of dicts:
                timestamp (ISO), energy_kwh (float),
                peak_power_kw (float|None), irradiance_wh_m2 (float|None)
        """

    @abstractmethod
    def get_inverter_data(
        self,
        site_id: str,
        start: datetime,
        end: datetime,
    ) -> list[dict]:
        """Retrieve inverter-level telemetry for a site.

        Returns:
            List of dicts:
                inverter_id (str), timestamp (ISO),
                power_kw (float), voltage_v (float|None),
                current_a (float|None), frequency_hz (float|None),
                temperature_c (float|None), status (str)
        """

    # ── BESS-specific (optional — raise NotImplementedError if N/A) ─────────

    def get_bess_data(
        self,
        site_id: str,
        start: datetime,
        end: datetime,
    ) -> list[dict]:
        """Retrieve BESS (battery) telemetry for a site.

        Returns:
            List of dicts:
                timestamp (ISO), soc_pct (float),
                power_kw (float), energy_charged_kwh (float|None),
                energy_discharged_kwh (float|None),
                temperature_c (float|None), status (str)

        Raises:
            CapabilityError: If the provider does not support BESS.
                (Subclasses NotImplementedError, so existing handlers keep
                working.)
        """
        raise CapabilityError(self.provider_name, Capability.BESS)

    # ── Alerts ──────────────────────────────────────────────────────────────

    @abstractmethod
    def get_active_alerts(self, site_id: str) -> list[dict]:
        """Return currently active alerts/alarms for a site.

        Returns:
            List of dicts:
                alert_id (str), severity (str),
                message (str), raised_at (ISO timestamp),
                device_id (str|None), device_type (str|None)
        """

    # ── Capability-gated extensions (default: named CapabilityError) ────────
    # These are additive: existing adapters that predate them keep working,
    # and a caller asking for something the platform cannot express gets a
    # loud, named refusal — never a stub shaped like data.

    def get_daily_cf(self, site_id: str, day: date) -> dict:
        """Per-device daily energy + capacity factor for one site-day.

        Returns:
            ``{device_key: {"kwh": float|None, "cf": float|None}}``

        **None means UNKNOWN, contractually.** A missing/unreadable bin is
        ``None``, never ``0.0`` — in this codebase a 0% CF classifies an
        inverter as non-working and raises a ticket. Coercing unknown to zero
        is the exact defect ``query_ae_production`` shipped with.
        """
        raise CapabilityError(self.provider_name, Capability.INVERTER_DAILY_CF)

    def get_hourly_cf(self, site_id: str, day: date) -> dict:
        """Per-device hourly CF series for one site-day.

        Returns:
            ``{device_key: [cf_pct|None] * 24}`` — 24 slots, ``None`` for
            unreadable hours. Values > 150% (data-gap catch-up bins) are
            clamped to ``None``, matching the AE client's established rule.
        """
        raise CapabilityError(self.provider_name, Capability.ENERGY_HOURLY)

    def get_expected_energy(self, site_id: str, start: date, end: date) -> list[dict]:
        """Actual vs modeled-expected vs insolation series for a site.

        Returns:
            List of dicts:
                timestamp (ISO), actual_kwh (float|None),
                expected_kwh (float|None), insolation_kwh_m2 (float|None)
        """
        raise CapabilityError(self.provider_name, Capability.EXPECTED_ENERGY)

    def get_meter_energy(self, site_id: str, year: int, month: int) -> list[dict]:
        """Revenue-meter energy for a calendar month.

        Returns:
            List of dicts:
                meter_id (str), meter_name (str), kwh (float|None)
        """
        raise CapabilityError(self.provider_name, Capability.REVENUE_METER)

    def discover_devices(self, site_id: str) -> list[dict]:
        """Normalized hardware inventory for a site.

        Returns:
            List of dicts:
                external_device_id (str), name (str),
                device_type (str: inverter|meter|bess|other),
                rated_kw (float|None)
        """
        raise CapabilityError(self.provider_name, Capability.SITE_DISCOVERY)