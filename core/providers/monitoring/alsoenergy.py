"""AlsoEnergy monitoring driver — wraps the battle-tested async client.

The client (``alsoenergy_client``, formerly ``modules/om-manager/lib/
ae_lib.py``) owns every AE API quirk: the shared token cache, the 12
spellings of ratedKw, None-means-unknown bins, the >150% hourly clamp.
This driver adapts it to the ``MonitoringProvider`` surface:

- **Token** via ``token_broker.get_ae_token()`` — never its own grant
  (AlsoEnergy revokes prior tokens on a new password login).
- **Async → sync** via the package bridge (one daemon-loop; a per-call
  ``asyncio.run`` closes the loop aiohttp's pool is bound to — Graph
  defect #3).
- ``site_id`` arguments are the AE numeric site id as a string — the
  ``monitoring_sources.external_site_id`` the resolver serves.
- Timezone: BinData is tz-sensitive. Methods accept ``tz=``; the caller
  (service layer) passes the binding's physical-site timezone. Default is
  Pacific, matching the fleet's majority.

Capabilities are declared for what is implemented and live-validated NOW.
REVENUE_METER and EXPECTED_ENERGY (Chart/6) join when meter-trueup
migrates onto the layer (plan PR7) — declaring them earlier would
claim coverage nothing has demonstrated.
"""
from __future__ import annotations

from datetime import date, datetime, timezone as _tz

import aiohttp

from core.providers.monitoring import alsoenergy_client as _client
from core.providers.monitoring._bridge import run_sync
from core.providers.monitoring.base import MonitoringProvider
from core.providers.monitoring.capabilities import Capability, CapabilityError
from core.providers.monitoring.factory import register_provider

DEFAULT_TZ = "America/Los_Angeles"


class AlsoEnergyDriver(MonitoringProvider):
    """AlsoEnergy PowerTrack REST driver (api.alsoenergy.com)."""

    capabilities = frozenset({
        Capability.SITE_DISCOVERY,
        Capability.ENERGY_DAILY,
        Capability.ENERGY_HOURLY,
        Capability.INVERTER_DAILY_CF,
        Capability.ALERTS,
        # BinMonth Diff over functionCode-PM meters — the exact path
        # meter-trueup live-verified against a billed invoice (71,480.25
        # kWh == invoice, 2026-06-12); logic shared via
        # alsoenergy_client.query_meter_month.
        Capability.REVENUE_METER,
        # Chart/6 "Production and Expected" — actual / AE loss-adjusted
        # expected model / plane-of-array insolation. Payload shapes
        # measured live 2026-08-12; shared via alsoenergy_client.query_chart6
        # + chart6_daily_series.
        Capability.EXPECTED_ENERGY,
    })

    def __init__(self, **_kwargs):
        # Credentials/token flow through the broker; nothing to inject here.
        self._sess: aiohttp.ClientSession | None = None
        # Per-site inverter inventory cache: multi-day consumers (the AE Live
        # production tool queries 7 days) would otherwise re-fetch Hardware
        # once per day. Instance-scoped, so a fresh driver sees fresh
        # hardware.
        self._inv_cache: dict[str, list[dict]] = {}

    @classmethod
    def from_env(cls) -> "AlsoEnergyDriver":
        return cls()

    @property
    def provider_name(self) -> str:
        return "alsoenergy"

    # ── internals ───────────────────────────────────────────────────────

    def _token(self) -> str:
        from core.providers.monitoring.token_broker import get_ae_token
        return get_ae_token()

    def _session(self) -> aiohttp.ClientSession:
        """Persistent session created ON the bridge loop (a session's pool
        binds to the loop that first uses it)."""
        if self._sess is None or self._sess.closed:
            async def _mk():
                return _client.new_session()
            self._sess = run_sync(_mk())
        return self._sess

    def close(self) -> None:
        if self._sess is not None and not self._sess.closed:
            run_sync(self._sess.close())
            self._sess = None

    def _site_inverters(self, site_id: str) -> list[dict]:
        cached = self._inv_cache.get(site_id)
        if cached is not None:
            return cached
        session, token = self._session(), self._token()
        _, raw = run_sync(_client.fetch_site_hardware(session, token, int(site_id)))
        devices = _client._unwrap_device_list(int(site_id), raw)
        if devices is None:
            return []
        inverters, _ = _client.parse_site_devices(int(site_id), devices)
        self._inv_cache[site_id] = inverters
        return inverters

    # ── MonitoringProvider surface ──────────────────────────────────────

    def list_sites(self) -> list[dict]:
        """From the client's site-name cache (refreshed by the O&M pipeline —
        AE renames sites and a stale name corrupts incident_tracker)."""
        return [{
            "site_id": str(sid),
            "name": name,
            "capacity_kw": None,
            "lat": None,
            "lon": None,
            "timezone": ("America/Chicago" if sid in _client.CDT_SITES
                         else "America/Puerto_Rico" if sid in _client.PUERTO_RICO_SITES
                         else DEFAULT_TZ),
            "status": "unknown",
        } for sid, name in sorted(_client.SITE_NAMES.items())]

    def get_site_status(self, site_id: str) -> dict:
        raise CapabilityError(
            self.provider_name, Capability.SITE_DISCOVERY,
            "AE serves no single live-status endpoint; site health derives "
            "from alerts + daily CF (om_manager pipeline)")

    def get_energy_production(self, site_id: str, start: date, end: date,
                              granularity: str = "daily") -> list[dict]:
        """Site-level daily energy: per-inverter BinData kWh summed over
        KNOWN readings. A day where every inverter is unknown yields
        energy_kwh=None — never a fabricated zero."""
        if granularity != "daily":
            raise CapabilityError(
                self.provider_name, Capability.ENERGY_HOURLY,
                "use get_hourly_cf for sub-daily AE data")
        out = []
        day = start
        from datetime import timedelta
        while day <= end:
            per_dev = self.get_daily_cf(site_id, day)
            known = [v["kwh"] for v in per_dev.values() if v["kwh"] is not None]
            out.append({
                "timestamp": day.isoformat(),
                "energy_kwh": round(sum(known), 3) if known else None,
                "peak_power_kw": None,
                "irradiance_wh_m2": None,
            })
            day += timedelta(days=1)
        return out

    def get_inverter_data(self, site_id: str, start: datetime,
                          end: datetime) -> list[dict]:
        raise CapabilityError(
            self.provider_name, Capability.INVERTER_TELEMETRY,
            "AE BinData serves energy/CF, not electricals — use "
            "get_daily_cf / get_hourly_cf")

    def get_active_alerts(self, site_id: str) -> list[dict]:
        session, token = self._session(), self._token()
        _, raw_alerts = run_sync(
            _client._fetch_site_alerts_raw(session, token, int(site_id)))
        now_utc = datetime.now(_tz.utc)
        rows: list[dict] = []
        for alert in raw_alerts:
            rows.extend(_client.normalize_raw_alert(int(site_id), alert, now_utc))
        # ABC alert shape; the client-native rows ride along in "raw" for
        # consumers migrating off fetch_open_alerts (alert_code, impact,
        # duration are load-bearing for O&M triage).
        return [{
            "alert_id": r["alert_id"],
            "severity": str(r["alert_impact"]),
            "message": r["alert_description"],
            "raised_at": r["fired_at"],
            "device_id": r["device_id"] or None,
            "device_type": None,
            "raw": r,
        } for r in rows]

    # ── Capability-gated extensions ─────────────────────────────────────

    def get_daily_cf(self, site_id: str, day: date, tz: str = DEFAULT_TZ) -> dict:
        """{hardwareId: {"kwh": float|None, "cf": float|None}} for one
        site-day. None is UNKNOWN, contractually — the client already
        enforces it; this wrapper must never 'tidy' it into 0.0."""
        inverters = self._site_inverters(site_id)
        if not inverters:
            return {}
        session, token = self._session(), self._token()
        res = run_sync(_client.query_bindata(
            session, token, inverters, day.isoformat(), tz))
        # Client spells the energy key "kWh"; the ABC contract says "kwh".
        return {hw: {"kwh": v["kWh"], "cf": v["cf"]} for hw, v in res.items()}

    def get_hourly_cf(self, site_id: str, day: date, tz: str = DEFAULT_TZ) -> dict:
        """{hardwareId: [cf_pct|None]*24}; >150% catch-up bins are already
        clamped to None by the client."""
        inverters = self._site_inverters(site_id)
        if not inverters:
            return {}
        session, token = self._session(), self._token()
        return run_sync(_client.query_bindata_hourly(
            session, token, inverters, day.isoformat(), tz))

    def get_expected_energy(self, site_id: str, start: date, end: date) -> list[dict]:
        """Daily actual vs AE modeled-expected vs insolation (Chart/6).

        A day with no data reports None fields — the expected model and the
        telemetry can disagree about coverage, and a fabricated zero on
        either side corrupts the PR ratio downstream."""
        session, token = self._session(), self._token()
        payload = run_sync(_client.query_chart6(
            session, token, int(site_id), start.isoformat(), end.isoformat()))
        return _client.chart6_daily_series(payload)

    def get_meter_energy(self, site_id: str, year: int, month: int,
                         tz: str = DEFAULT_TZ) -> list[dict]:
        """Revenue-meter kWh for a calendar month — ALL functionCode-PM
        meters (large sites have several; summing only the first under-reads
        the site, which looked like a 2x billing mismatch until checked).
        kwh None = the meter served nothing for the month (unknown, not
        zero)."""
        session, token = self._session(), self._token()
        _, raw = run_sync(_client.fetch_site_hardware(session, token, int(site_id)))
        devices = _client._unwrap_device_list(int(site_id), raw)
        if devices is None:
            return []
        _, meters = _client.parse_site_devices(int(site_id), devices)
        if not meters:
            return []
        kwh_by_hw = run_sync(_client.query_meter_month(
            session, token, int(site_id), meters, year, month, tz))
        return [{
            "meter_id": str(m["hardwareId"]),
            "meter_name": m["name"],
            "kwh": kwh_by_hw.get(m["hardwareId"]),
        } for m in meters]

    def discover_devices(self, site_id: str) -> list[dict]:
        session, token = self._session(), self._token()
        _, raw = run_sync(_client.fetch_site_hardware(session, token, int(site_id)))
        devices = _client._unwrap_device_list(int(site_id), raw)
        if devices is None:
            return []
        inverters, meters = _client.parse_site_devices(int(site_id), devices)
        out = [{
            "external_device_id": str(i["hardwareId"]),
            "name": i["name"],
            "device_type": "inverter",
            "rated_kw": i["ratedKw"],
            "raw": i,
        } for i in inverters]
        out += [{
            "external_device_id": str(m["hardwareId"]),
            "name": m["name"],
            "device_type": "meter",
            "rated_kw": None,
            "raw": m,
        } for m in meters]
        return out


register_provider("alsoenergy", AlsoEnergyDriver)
