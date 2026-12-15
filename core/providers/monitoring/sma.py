"""SMA (ennexOS / smaapis.de) monitoring driver — STUB, sandbox-unvalidated.

Written 2026-08-12 against the REAL sandbox OpenAPI spec
(https://sandbox.smaapis.de/monitoring/swagger/v1/swagger.json, API build
1.39). Endpoints, set types, periods, and response property names below are
verbatim from that spec — but NO request has been made yet (no credentials),
so this driver:

  * declares **zero capabilities** — every capability-gated call refuses by
    name (a stub shaped like data is the failure this codebase keeps
    finding: Graph, Gmail, the SolarEdge inverter stub);
  * is **not registered** with the factory. Registration + capability
    declaration flip together when ``tests/live/test_sma_live.py`` passes
    against the sandbox — the same ratchet the SolarEdge suite uses.
    ``tests/unit/test_energy_capabilities.py`` pins the not-registered-
    while-unvalidated state so this cannot be forgotten the way the
    unregistered-but-finished SolarEdge adapter once was.

Spec facts (v1, sandbox server https://sandbox.smaapis.de/monitoring):
  GET /v1/plants                              -> {plants: [{plantId, name,
      timezone, status, ...}]}   (Filter/WithStatus/... query params)
  GET /v1/plants/{plantId}/devices            -> {plant, devices:
      [{deviceId, name, serial, vendor, product, productId, type,
        generatorPower, generatorPowerDc, isActive, ...}]}
  GET /v1/plants/{plantId}/measurements/sets/{setType}/{period}
      setType in {EnergyBalance, GridSettings, Sensor, EnergyAndPowerPv}
      period  in {Recent, Day, Week, Month, Year, Total}; ?Date=...
      -> {plant, setType, resolution in {OneMinute..OneYear},
          set: [{time, pvGeneration, gridFeedIn, batteryCharging,
                 batteryStateOfCharge, ...}]}     (EnergyBalance shape)
  GET /v1/devices/{deviceId}/measurements/sets/{setType}/{period}
      setType in {EnergyAndPowerBattery, EnergyAndPowerConsumption,
      EnergyAndPowerInOut, EnergyAndPowerPv, EnergyMix, PowerAc, EnergyDc,
      PowerDc, Sensor}
  Auth: Bearer token (OAuth2) in the Authorization header; token endpoint
  is auth.smaapis.de (client credentials + per-plant owner consent for
  production; the sandbox needs no consent).

Open until sandbox validation (do NOT guess these):
  * measurement UNITS (Wh vs kWh per bin) — pinned by the live suite
    against a hand-computed value before INVERTER_DAILY_CF is declared;
  * whether ``period=Month`` serves OneDay-resolution bins (the natural
    daily-energy path) on sandbox plants;
  * token endpoint path + payload shape for the sandbox client.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import date
from typing import Optional

import httpx

from core.providers.monitoring.base import MonitoringProvider
from core.providers.monitoring.capabilities import Capability, CapabilityError
from core.providers.monitoring.local_overlay import load_section, save_section

logger = logging.getLogger(__name__)

SANDBOX_BASE = "https://sandbox.smaapis.de/monitoring"
PRODUCTION_BASE = "https://smaapis.de/monitoring"
AUTH_URL = "https://auth.smaapis.de/oauth2/token"


class SMADriver(MonitoringProvider):
    """SMA ennexOS Monitoring API driver (sandbox-first stub)."""

    # Deliberately EMPTY until the sandbox live suite demonstrates each
    # capability. The ratchet in tests/live/test_sma_live.py fails once live
    # data works, naming the declarations to add:
    # SITE_DISCOVERY, ENERGY_DAILY, ENERGY_HOURLY, INVERTER_DAILY_CF.
    capabilities: frozenset = frozenset()

    def __init__(
        self,
        client_id: str = "",
        client_secret: str = "",
        environment: str = "sandbox",
        **kwargs,
    ):
        self._client_id = client_id or os.environ.get("SMA_CLIENT_ID", "")
        self._client_secret = client_secret or os.environ.get("SMA_CLIENT_SECRET", "")
        self._base = SANDBOX_BASE if environment != "production" else PRODUCTION_BASE
        self._environment = environment
        self._timeout = kwargs.get("timeout", 30)
        self._access_token: str = ""
        self._token_expiry: float = 0.0
        self._load_overlay()

    @classmethod
    def from_env(cls) -> "SMADriver":
        """Build from SMA_CLIENT_ID / SMA_CLIENT_SECRET / SMA_ENVIRONMENT."""
        return cls(environment=os.environ.get("SMA_ENVIRONMENT", "sandbox"))

    @property
    def provider_name(self) -> str:
        return "sma"

    def _has_credentials(self) -> bool:
        return bool(self._client_id and self._client_secret)

    # ── Token persistence (local_overlay, same mechanics as Enphase) ─────

    def _overlay_section(self) -> str:
        return "sma" if self._environment == "production" else "sma-sandbox"

    def _load_overlay(self):
        try:
            saved = load_section(self._overlay_section())
            exp = saved.get("token_expiry", 0)
            if saved.get("access_token") and exp > time.time():
                self._access_token = saved["access_token"]
                self._token_expiry = exp
        except Exception as exc:
            logger.debug("SMA overlay load skipped: %s", exc)

    def _save_overlay(self):
        save_section(self._overlay_section(), {
            "access_token": self._access_token,
            "token_expiry": self._token_expiry,
        })

    def _token(self) -> str:
        """OAuth2 client-credentials bearer.

        Token endpoint shape is UNVERIFIED until sandbox credentials exist —
        the first live run pins it (grant_type=client_credentials, form
        encoded, per developer.sma.de; adjust here if the sandbox differs).
        """
        if not self._has_credentials():
            raise CapabilityError(
                self.provider_name, Capability.SITE_DISCOVERY,
                "no SMA_CLIENT_ID/SMA_CLIENT_SECRET configured")
        if self._access_token and time.time() < self._token_expiry - 60:
            return self._access_token
        resp = httpx.post(AUTH_URL, data={
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }, timeout=self._timeout)
        resp.raise_for_status()
        tok = resp.json()
        self._access_token = tok.get("access_token", "")
        self._token_expiry = time.time() + int(tok.get("expires_in", 3600))
        if not self._access_token:
            raise RuntimeError(f"SMA auth response missing access_token: "
                               f"{list(tok.keys())}")
        self._save_overlay()
        return self._access_token

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        resp = httpx.get(
            f"{self._base}{path}", params=params or {},
            headers={"Authorization": f"Bearer {self._token()}"},
            timeout=self._timeout)
        resp.raise_for_status()
        return resp.json()

    # ── MonitoringProvider surface (spec-shaped; sandbox-unvalidated) ────

    def list_sites(self) -> list[dict]:
        """GET /v1/plants — PlantStatusList."""
        data = self._get("/v1/plants")
        return [{
            "site_id": str(p.get("plantId", "")),
            "name": p.get("name", ""),
            "capacity_kw": None,
            "lat": None,
            "lon": None,
            "timezone": p.get("timezone", "UTC"),
            "status": p.get("status", "unknown"),
        } for p in data.get("plants", [])]

    def get_site_status(self, site_id: str) -> dict:
        """GET /v1/plants/{plantId}/status (spec: PlantStatus)."""
        data = self._get(f"/v1/plants/{site_id}/status")
        return {
            "site_id": site_id,
            "status": data.get("status", "unknown"),
            "last_communication": None,
            "current_power_kw": None,
            "today_energy_kwh": None,
        }

    def get_energy_production(self, site_id: str, start: date, end: date,
                              granularity: str = "daily") -> list[dict]:
        """Plant EnergyBalance / EnergyAndPowerPv measurements.

        Daily series intended via period=Month (OneDay resolution) filtered
        to [start, end] — resolution behavior and UNITS are unverified until
        sandbox validation, so this raises until the capability is declared.
        """
        self._require(Capability.ENERGY_DAILY,
                      "sandbox-unvalidated stub — units and period/resolution "
                      "behavior must be pinned live first")
        raise AssertionError("unreachable")  # _require always raises today

    def get_inverter_data(self, site_id: str, start, end) -> list[dict]:
        self._require(Capability.INVERTER_TELEMETRY,
                      "device PowerAc/EnergyDc sets exist in the spec but are "
                      "sandbox-unvalidated")
        raise AssertionError("unreachable")

    def get_active_alerts(self, site_id: str) -> list[dict]:
        raise CapabilityError(
            self.provider_name, Capability.ALERTS,
            "the Monitoring API serves plant/device logs, not an alerts "
            "queue; deliberately undeclared")

    def get_daily_cf(self, site_id: str, day: date, tz: str = "") -> dict:
        """Per-device daily kWh/CF via device EnergyAndPowerPv (period=Day)
        divided by DeviceInfos.generatorPower — sandbox-unvalidated."""
        self._require(Capability.INVERTER_DAILY_CF,
                      "sandbox-unvalidated stub — CF denominator "
                      "(generatorPower vs generatorPowerDc) and units must "
                      "be pinned live first")
        raise AssertionError("unreachable")

    def discover_devices(self, site_id: str) -> list[dict]:
        """GET /v1/plants/{plantId}/devices — DeviceInfos carries serial,
        vendor, product and generatorPower (the rated-kW source)."""
        self._require(Capability.SITE_DISCOVERY,
                      "sandbox-unvalidated stub")
        raise AssertionError("unreachable")

    # Spec-shaped normalizers, unit-testable today (pure), used by the
    # methods above once capabilities flip:

    @staticmethod
    def normalize_devices(response: dict) -> list[dict]:
        """PlantManagementPlantDevicesResponse -> normalized device rows."""
        out = []
        for d in response.get("devices", []):
            if d.get("isActive") is False:
                continue
            gen_w = d.get("generatorPower")
            out.append({
                "external_device_id": str(d.get("deviceId", "")),
                "name": d.get("name", ""),
                "device_type": "inverter" if (d.get("type") or "").lower()
                in ("inverter", "solar inverters", "pv inverter")
                else (d.get("type") or "other").lower(),
                # generatorPower is WATTS per the spec examples — kW here.
                # Confirmed against the spec only; live-pinned before use.
                "rated_kw": (float(gen_w) / 1000.0) if gen_w else None,
                "raw": d,
            })
        return out

    @staticmethod
    def normalize_energy_series(response: dict) -> list[dict]:
        """PlantMeasurementSetsResponse (EnergyBalance/EnergyAndPowerPv) ->
        [{timestamp, pv_generation, ...}] preserving None for absent
        properties (the spec marks every measurement nullable)."""
        rows = []
        for entry in response.get("set") or []:
            rows.append({
                "timestamp": entry.get("time"),
                "pv_generation": entry.get("pvGeneration"),
                "grid_feed_in": entry.get("gridFeedIn"),
                "battery_soc_pct": entry.get("batteryStateOfCharge"),
            })
        return rows


# NOT registered with the factory — registration flips together with the
# capability declarations when tests/live/test_sma_live.py passes against
# the sandbox. Pinned by tests/unit/test_energy_capabilities.py.
