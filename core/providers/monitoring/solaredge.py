"""SolarEdge monitoring adapter — implements MonitoringProvider ABC.

Uses the SolarEdge monitoring API (https://monitoringapi.solaredge.com)
to fetch site/inverter/BESS telemetry and normalise into the unified schema.

Degrades gracefully when SOLAREDGE_API_KEY is not set.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from typing import Optional

import httpx

from core.providers.monitoring.base import MonitoringProvider
from core.providers.monitoring.capabilities import Capability, CapabilityError
from core.providers.monitoring.errors import ProviderAuthError, ProviderUnavailable
from core.providers.monitoring.factory import register_provider

logger = logging.getLogger(__name__)


class SolarEdgeAdapter(MonitoringProvider):
    """SolarEdge monitoring API adapter.

    Rate-limit context (architectural, not a detail): 300 requests/day per
    site and 3 concurrent calls per source IP. Consumers must budget.
    """

    BASE_URL = "https://monitoringapi.solaredge.com"

    capabilities = frozenset({
        Capability.SITE_DISCOVERY,
        Capability.ENERGY_DAILY,
        Capability.ENERGY_HOURLY,
        Capability.ALERTS,
        # INVERTER_TELEMETRY deliberately NOT declared yet: the previous
        # get_inverter_data returned inventory rows with every electrical
        # field None — a stub shaped like data. It is declared only when the
        # real /equipment/{site}/{sn}/data endpoint lands, live-validated.
    })

    def __init__(self, api_key: Optional[str] = None, **kwargs):
        self._api_key = api_key or os.environ.get("SOLAREDGE_API_KEY", "")
        self._timeout = kwargs.get("timeout", 30)

    @classmethod
    def from_env(cls) -> "SolarEdgeAdapter":
        """Build from SOLAREDGE_API_KEY (the bare-ctor behavior, named)."""
        return cls()

    @property
    def provider_name(self) -> str:
        return "solaredge"

    def _headers(self) -> dict:
        return {"Accept": "application/json"}

    def _get(self, path: str, params: dict, budget_scope: str = "") -> dict:
        # Every request charges the (provider, site) daily budget — 300/day
        # per site; a refused charge raises BudgetExhausted BEFORE burning
        # quota into 429s.
        if budget_scope:
            from core.providers.monitoring.budget import charge
            charge("solaredge", budget_scope)
        params["api_key"] = self._api_key
        # The v1 API takes the key as a QUERY parameter, so httpx's own error
        # text ("Client error '410 Gone' for url '...?api_key=<key>'") carries
        # the credential, and every caller below logs it with
        # logger.exception — measured 2026-11-30: both tenant keys printed in
        # a test run. Re-raise with the path and status only, `from None` so
        # the original (URL-bearing) exception is not chained into the
        # traceback either.
        try:
            r = httpx.get(f"{self.BASE_URL}{path}", params=params,
                          headers=self._headers(), timeout=self._timeout)
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            cls = ProviderAuthError if status == 401 else ProviderUnavailable
            raise cls(f"SolarEdge {path}: HTTP {status} "
                      f"{e.response.reason_phrase}") from None
        except httpx.RequestError as e:
            raise ProviderUnavailable(
                f"SolarEdge {path}: {type(e).__name__}: "
                f"{self._redact(str(e))}") from None
        return r.json()

    def _redact(self, text: str) -> str:
        return text.replace(self._api_key, "***") if self._api_key else text

    def list_sites(self) -> list[dict]:
        if not self._api_key:
            logger.warning("SolarEdge API key not configured")
            return []
        try:
            # size is capped at 100 by the live API (verified 2026-08-13:
            # size=500 returns HTTP 400 "must be less than or equal to 100").
            data = self._get("/sites/list.json", {"size": 100})
            sites = data.get("sites", {}).get("site", [])
            return [{
                "site_id": str(s.get("id", "")),
                "name": s.get("name", ""),
                "capacity_kw": s.get("peakPower", None),
                "lat": s.get("location", {}).get("lat"),
                "lon": s.get("location", {}).get("lon"),
                "timezone": s.get("location", {}).get("timeZone", "UTC"),
                "status": s.get("status", "unknown"),
            } for s in sites]
        except Exception as e:
            logger.exception("SolarEdge list_sites failed: %s", e)
            return []

    def get_site_status(self, site_id: str) -> dict:
        if not self._api_key:
            return {"site_id": site_id, "status": "unknown",
                    "last_communication": None, "current_power_kw": None,
                    "today_energy_kwh": None}
        try:
            data = self._get(f"/site/{site_id}/overview.json", {})
            ov = data.get("overview", {})
            return {
                "site_id": site_id,
                "status": "online" if ov.get("isCommunicationOk") else "offline",
                "last_communication": ov.get("lastUpdateTime"),
                "current_power_kw": ov.get("currentPower", {}).get("power"),
                "today_energy_kwh": ov.get("lastDayData", {}).get("energy"),
            }
        except Exception as e:
            logger.exception("SolarEdge get_site_status failed: %s", e)
            return {"site_id": site_id, "status": "error",
                    "last_communication": None, "current_power_kw": None,
                    "today_energy_kwh": None}

    def get_energy_production(self, site_id: str, start: date, end: date,
                              granularity: str = "daily") -> list[dict]:
        if not self._api_key:
            return []
        try:
            # timeUnit is a resolution ENUM (QUARTER_OF_AN_HOUR|HOUR|DAY|
            # WEEK|MONTH|YEAR), NOT the granularity name — the old
            # granularity.upper() produced "DAILY" and the API 400'd
            # ("Resolution DAILY is not supported", verified live
            # 2026-08-13). Energy values come back in WATT-HOURS (response
            # unit: "Wh"), so value/1000 -> kWh.
            time_unit = {
                "daily": "DAY",
                "hourly": "HOUR",
                "15min": "QUARTER_OF_AN_HOUR",
            }.get(granularity, "DAY")
            data = self._get(f"/site/{site_id}/energy.json", {
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "timeUnit": time_unit,
            })
            vals = data.get("energy", {}).get("values", [])
            return [{
                "timestamp": v.get("date"),
                "energy_kwh": ((v.get("value") or 0) / 1000.0
                               if v.get("value") is not None else None),
                "peak_power_kw": None,
                "irradiance_wh_m2": None,
            } for v in vals]
        except Exception as e:
            logger.exception("SolarEdge get_energy_production failed: %s", e)
            return []

    def discover_devices(self, site_id: str) -> list[dict]:
        """GET /equipment/{siteId}/list — inverters/SMIs with name,
        manufacturer, model, serialNumber (spec: se_monitoring_api.pdf,
        Components List). The live response wraps the items under
        ``reporters.list`` (verified 2026-08-13; the old ``data["list"]``
        unwrap returned [] against the real API). The reporters are the
        inverter/SMI components, so device_type is "inverter"; the list
        carries no rating (kWpDC is null)."""
        if not self._api_key:
            return []
        try:
            data = self._get(f"/equipment/{site_id}/list", {},
                             budget_scope=site_id)
            reporters = data.get("reporters") or {}
            items = reporters.get("list") or data.get("list") or []
            return [{
                "external_device_id": (e.get("serialNumber") or "").strip(),
                "name": e.get("name", ""),
                "device_type": "inverter",
                "rated_kw": None,      # list endpoint carries no rating
                "raw": e,
            } for e in items]
        except Exception as e:
            logger.exception("SolarEdge discover_devices failed: %s", e)
            return []

    def get_inverter_data(self, site_id: str, start: datetime,
                          end: datetime) -> list[dict]:
        """GET /equipment/{siteId}/{serialNumber}/data per inverter.

        Spec (se_monitoring_api.pdf, Inverter Technical Data): startTime/
        endTime as ``yyyy-MM-DD hh:mm:ss``, window limited to ONE WEEK (403
        beyond it — so the range is chunked); response is
        ``data.telemetries[]`` with ``date``, ``totalActivePower``,
        ``dcVoltage``, ``temperature``, ``inverterMode`` and per-phase
        ``L1Data{acCurrent, acVoltage, acFrequency}``. Attributes the
        inverter's firmware doesn't support are OMITTED — mapped to None
        (unknown), never fabricated.

        Replaces the old inventory stub whose rows carried all-None
        electricals — a stub shaped like data.
        """
        if not self._api_key:
            raise CapabilityError(
                self.provider_name, Capability.INVERTER_TELEMETRY,
                "no SOLAREDGE_API_KEY configured")
        fmt = "%Y-%m-%d %H:%M:%S"
        rows: list[dict] = []
        for dev in self.discover_devices(site_id):
            serial = dev["external_device_id"]
            if not serial:
                continue
            win_start = start
            while win_start < end:
                win_end = min(win_start + timedelta(days=7), end)
                try:
                    data = self._get(
                        f"/equipment/{site_id}/{serial}/data",
                        {"startTime": win_start.strftime(fmt),
                         "endTime": win_end.strftime(fmt)},
                        budget_scope=site_id)
                except Exception as e:
                    logger.exception("SolarEdge inverter data failed for %s: %s",
                                     serial, e)
                    win_start = win_end
                    continue
                for t in (data.get("data") or {}).get("telemetries", []):
                    l1 = t.get("L1Data") or {}
                    power_w = t.get("totalActivePower")
                    rows.append({
                        "inverter_id": serial,
                        "timestamp": t.get("date"),
                        "power_kw": (power_w / 1000.0
                                     if power_w is not None else None),
                        "voltage_v": l1.get("acVoltage"),
                        "current_a": l1.get("acCurrent"),
                        "frequency_hz": l1.get("acFrequency"),
                        "temperature_c": t.get("temperature"),
                        "status": t.get("inverterMode", "unknown"),
                    })
                win_start = win_end
        return rows

    def get_active_alerts(self, site_id: str) -> list[dict]:
        if not self._api_key:
            return []
        try:
            data = self._get(f"/site/{site_id}/alerts.json", {})
            alerts = data.get("alerts", {}).get("alert", [])
            return [{
                "alert_id": str(a.get("alertId", "")),
                "severity": a.get("severity", "info"),
                "message": a.get("description", ""),
                "raised_at": a.get("date"),
                "device_id": a.get("deviceKey"),
                "device_type": a.get("deviceType"),
            } for a in alerts]
        except Exception as e:
            logger.exception("SolarEdge get_active_alerts failed: %s", e)
            return []


register_provider("solaredge", SolarEdgeAdapter)