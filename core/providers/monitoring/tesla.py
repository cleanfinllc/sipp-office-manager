"""Tesla Fleet API monitoring provider for Powerwall / solar sites.

Reads live_status, site_info, and calendar_history from Tesla's Fleet API.
Requires OAuth2 tokens stored as environment variables:
  TESLA_ACCESS_TOKEN, TESLA_REFRESH_TOKEN, TESLA_CLIENT_ID

Graceful skip (R6): if TESLA_ACCESS_TOKEN is absent, all methods log
a warning and return empty results — the surrounding flow still succeeds.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, datetime
from typing import Optional
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from core.providers.monitoring.base import MonitoringProvider
from core.providers.monitoring.capabilities import Capability
from core.providers.monitoring.errors import ProviderAuthError, ProviderUnavailable
from core.providers.monitoring.factory import register_provider
from core.providers.monitoring.local_overlay import load_section, save_section

log = logging.getLogger("tesla_provider")

# Region-scoped Fleet API host (NA default; developer.tesla.com/docs/fleet-api)
_REGION = __import__("os").environ.get("TESLA_REGION", "na")
BASE_URL = f"https://fleet-api.prd.{_REGION}.vn.cloud.tesla.com"
# Documented Fleet API token endpoint (developer.tesla.com/docs/fleet-api):
AUTH_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3"


def _tesla_ts(dt, end_of_day=False):
    """Tesla calendar_history requires full ISO-8601 WITH tz offset —
    bare dates 400 (verified live 2026-06-12)."""
    from datetime import datetime, time as _time
    from zoneinfo import ZoneInfo
    from urllib.parse import quote
    tz = ZoneInfo("America/Los_Angeles")
    if not isinstance(dt, datetime):
        dt = datetime.combine(dt, _time(23, 59, 59) if end_of_day else _time(0, 0, 0))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz,
                        hour=23 if end_of_day else dt.hour,
                        minute=59 if end_of_day else dt.minute,
                        second=59 if end_of_day else dt.second)
    return quote(dt.isoformat(), safe="")


def calendar_series(resp) -> list[dict]:
    """The ``time_series`` list out of a calendar_history response.

    Live-verified 2026-06-12: ``response`` is a DICT whose ``time_series``
    holds 5-minute Wh buckets. ``get_energy_production`` used to accept only a
    bare list, so against the real shape it returned ``[]`` on every call.
    A bare list is still accepted (older fixtures).
    """
    body = (resp or {}).get("response") or {}
    if isinstance(body, dict):
        series = body.get("time_series")
        return series if isinstance(series, list) else []
    return body if isinstance(body, list) else []


def daily_totals(series: list[dict]) -> dict[str, dict[str, float]]:
    """Per-local-day Wh sums from 5-minute buckets (``timestamp[:10]``).

    ``solar_seen`` is False for a day whose buckets carried no solar value at
    all -- that day has no measurement, which is not a 0 kWh day.
    """
    daily: dict[str, dict] = {}
    for pt in series:
        day = str(pt.get("timestamp", ""))[:10]
        if not day:
            continue
        d = daily.setdefault(day, {"in": 0.0, "out": 0.0, "solar": 0.0,
                                   "solar_seen": False})
        d["in"] += ((pt.get("battery_energy_imported_from_grid") or 0)
                    + (pt.get("battery_energy_imported_from_solar") or 0)
                    + (pt.get("battery_energy_imported_from_generator") or 0))
        d["out"] += pt.get("battery_energy_exported") or 0
        solar = pt.get("solar_energy_exported")
        if solar is None:
            solar = pt.get("solar_energy")          # older / alternate key
        if solar is not None:
            d["solar"] += solar
            d["solar_seen"] = True
    return daily


class TeslaProvider(MonitoringProvider):
    """Tesla Fleet API — Powerwall + solar monitoring.

    Credentials are injected via the constructor; ``from_env()`` builds the
    adapter from the ``TESLA_*`` environment variables (the pre-injection
    behavior) and is the factory's no-kwargs fallback.
    """

    capabilities = frozenset({
        Capability.BESS,
        # list_sites/get_site_status/get_energy_production exist but serve the
        # single configured energy site; Fleet API exposes no inverter
        # telemetry and no alerts endpoint for energy sites.
        Capability.SITE_DISCOVERY,
        Capability.ENERGY_DAILY,
    })

    def __init__(
        self,
        access_token: str = "",
        refresh_token: str = "",
        client_id: str = "",
        client_secret: str = "",
        site_id: str = "",
        **_kwargs,
    ):
        # Kwarg wins; env is the fallback (SolarEdgeAdapter's pattern). A bare
        # TeslaProvider() therefore behaves exactly as before — production
        # (oem_adapter_ingest run_bess_ingestion) and the powerwall tests both
        # construct it bare and expect env-reading.
        # .strip(): deploy.py seeds never-uploaded secrets with a
        # whitespace-only version (Cloud Run refuses a versionless secret-ref)
        # and its contract says "Consumers strip". "\n" is truthy, so without
        # the strip a deployment with NO Tesla credentials presented as one
        # with BAD credentials — "auth failed (412)" instead of the honest
        # "credentials not configured" the same code reported locally.
        self._access_token = access_token or os.environ.get("TESLA_ACCESS_TOKEN", "").strip()
        self._refresh_token = refresh_token or os.environ.get("TESLA_REFRESH_TOKEN", "").strip()
        self._client_id = client_id or os.environ.get("TESLA_CLIENT_ID", "").strip()
        self._client_secret = client_secret or os.environ.get("TESLA_CLIENT_SECRET", "").strip()
        self._site_id = site_id or os.environ.get("TESLA_ENERGY_SITE_ID", "").strip()
        self._token_expiry: float = 0.0
        self._load_overlay()

    @classmethod
    def from_env(cls) -> "TeslaProvider":
        """Build from TESLA_* env vars (the bare-ctor behavior, named)."""
        return cls()

    # ── Token persistence ───────────────────────────────────────────

    def _load_overlay(self):
        """Load persisted tokens; the store WINS over the env seed.

        Tesla rotates the refresh token on use, so TESLA_REFRESH_TOKEN is a
        one-time seed. Previously the rotated value was kept in memory only and
        discarded at process exit, so every run replayed the original env token
        until it died with 'login_required: The refresh_token is invalid'.
        """
        try:
            saved = load_section("tesla")
            # Client credentials: store FILLS BLANKS only. They do not rotate,
            # so a deliberate operator export must win over a stale stored
            # value — the opposite precedence from the rotating tokens below.
            # They live here (rather than four more env-sourced value-secrets)
            # because the store already reaches cloud jobs via
            # SECRET_MONITORING_TOKENS with no rebuild.
            if not self._client_id:
                self._client_id = (saved.get("client_id") or "").strip()
            if not self._client_secret:
                self._client_secret = (saved.get("client_secret") or "").strip()
            if saved.get("refresh_token"):
                self._refresh_token = saved["refresh_token"]
            if saved.get("access_token"):
                exp = saved.get("token_expiry", 0)
                if exp > time.time():
                    self._access_token = saved["access_token"]
                    self._token_expiry = exp
        except Exception as exc:
            log.debug("Tesla overlay load skipped: %s", exc)

    def _save_overlay(self):
        """Persist the rotated refresh token so the next run doesn't replay a dead one."""
        values = {"refresh_token": self._refresh_token}
        if self._access_token:
            values["access_token"] = self._access_token
            values["token_expiry"] = self._token_expiry
        save_section("tesla", values)

    # ── Provider metadata ───────────────────────────────────────────

    @property
    def provider_name(self) -> str:
        return "tesla"

    # ── Token helpers ───────────────────────────────────────────────

    def _has_credentials(self) -> bool:
        # refresh-token credentials are the normal case (access tokens live ~8h)
        return bool(self._access_token or
                    (self._refresh_token and self._client_id and self._client_secret))

    def _maybe_refresh(self) -> bool:
        """Refresh the access token if a refresh token is available.

        Returns True if a valid access token exists after the attempt.
        """
        if self._access_token and time.time() < self._token_expiry:
            return True
        if not self._refresh_token or not self._client_id:
            return bool(self._access_token)
        try:
            # form-urlencoded incl. client_secret — verified live 2026-06-12
            # (JSON body / missing secret → 400/401)
            from urllib.parse import urlencode
            data = urlencode({
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            }).encode()
            req = Request(
                f"{AUTH_URL}/token",
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read())
            self._access_token = body.get("access_token", self._access_token)
            new_rt = body.get("refresh_token")
            if new_rt:
                self._refresh_token = new_rt
            expires_in = body.get("expires_in", 3600)
            self._token_expiry = time.time() + expires_in - 60
            self._save_overlay()   # rotation is single-use — persist or lose it
            log.info("Tesla token refreshed, expires in %ds", expires_in)
            return True
        except Exception as exc:
            log.warning("Tesla token refresh failed: %s", exc)
            return bool(self._access_token)

    # ── Low-level API call ──────────────────────────────────────────

    def _api(self, path: str, strict: bool = False) -> Optional[dict]:
        """Make an authenticated GET to the Tesla Fleet API.

        ``strict=True`` raises instead of returning None: ``ProviderAuthError``
        for a missing/refused token (401/403), ``ProviderUnavailable`` for
        anything else. Measurement callers use it -- an expired refresh chain
        must not read as "the site produced nothing".
        """
        if not self._maybe_refresh():
            log.warning("Tesla API call skipped — no credentials")
            if strict:
                raise ProviderAuthError("Tesla: no valid access token")
            return None
        url = f"{BASE_URL}{path}"
        req = Request(url, headers={"Authorization": f"Bearer {self._access_token}"})
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except HTTPError as exc:
            if exc.code == 401:
                log.warning("Tesla API 401 — token may be expired")
            else:
                log.warning("Tesla API HTTP %d on %s", exc.code, path)
            if strict:
                if exc.code in (401, 403):
                    raise ProviderAuthError(
                        f"Tesla API {exc.code} on {path} — token expired or revoked") from exc
                raise ProviderUnavailable(f"Tesla API HTTP {exc.code} on {path}") from exc
            return None
        except URLError as exc:
            log.warning("Tesla API network error: %s", exc)
            if strict:
                raise ProviderUnavailable(f"Tesla API network error: {exc}") from exc
            return None
        except ValueError as exc:                   # malformed JSON body
            if strict:
                raise ProviderUnavailable(f"Tesla API returned malformed JSON: {exc}") from exc
            return None

    # ── Site-level operations ───────────────────────────────────────

    def list_sites(self) -> list[dict]:
        """Return configured site (single-site for residential Powerwall).

        When TESLA_ENERGY_SITE_ID is unset, discover it from /api/1/products
        (energy products carry energy_site_id/site_name — verified live
        2026-06-12 against a residential Energy Gateway).
        """
        if not self._site_id:
            if not self._has_credentials():
                log.info("Tesla list_sites skipped — no credentials")
                return []
            raw = self._api("/api/1/products") or {}
            energy = [p for p in raw.get("response", [])
                      if p.get("device_type") == "energy" and p.get("energy_site_id")]
            if energy:
                self._site_id = str(energy[0]["energy_site_id"])
                return [{"site_id": self._site_id,
                         "name": energy[0].get("site_name", "Tesla Site"),
                         "capacity_kw": None, "lat": None, "lon": None,
                         "timezone": "America/Los_Angeles", "status": "active"}]
            log.info("Tesla list_sites: no energy products on this account")
            return []
        site_info = self._get_site_info()
        if site_info is None:
            return [{"site_id": self._site_id, "name": "Tesla Site", "capacity_kw": None,
                      "lat": None, "lon": None, "timezone": "America/Los_Angeles",
                      "status": "unknown"}]
        return [site_info]

    def get_site_status(self, site_id: str) -> dict:
        live = self._get_live_status()
        if live is None:
            return {"site_id": site_id, "status": "unknown",
                    "last_communication": None, "current_power_kw": None,
                    "today_energy_kwh": None}
        return {
            "site_id": site_id,
            "status": "online" if live.get("grid_status") == "Active" else "offline",
            "last_communication": live.get("grid_status_time"),
            "current_power_kw": live.get("battery_power") or 0,
            "today_energy_kwh": None,
        }

    # ── Time-series data ────────────────────────────────────────────

    def get_energy_production(
        self, site_id: str, start: date, end: date, granularity: str = "daily"
    ) -> list[dict]:
        if not self._has_credentials():
            return []
        # Daily totals only (the call that was live-verified). The URL used to
        # carry a second, conflicting ``period=`` pair.
        resp = self._api(
            f"/api/1/energy_sites/{site_id}/calendar_history"
            f"?kind=energy&start_date={_tesla_ts(start)}"
            f"&end_date={_tesla_ts(end, end_of_day=True)}"
            f"&period=day&time_zone=America/Los_Angeles",
            strict=True,
        )
        if not resp:
            return []
        daily = daily_totals(calendar_series(resp))
        return [{
            "timestamp": day,
            "energy_kwh": round(daily[day]["solar"] / 1000, 3),
            "peak_power_kw": None,
            "irradiance_wh_m2": None,
        } for day in sorted(daily) if daily[day]["solar_seen"]]

    def get_inverter_data(
        self, site_id: str, start: datetime, end: datetime
    ) -> list[dict]:
        # Tesla API does not expose inverter-level telemetry
        return []

    # ── BESS-specific ───────────────────────────────────────────────

    def get_bess_data(
        self, site_id: str, start: datetime, end: datetime
    ) -> list[dict]:
        """Fetch calendar_history energy data and extract battery metrics."""
        if not self._has_credentials() or start is None or end is None:
            return []
        resp = self._api(
            f"/api/1/energy_sites/{site_id}/calendar_history"
            f"?kind=energy&start_date={_tesla_ts(start)}"
            f"&end_date={_tesla_ts(end, end_of_day=True)}"
            f"&period=day&time_zone=America/Los_Angeles"
        )
        if not resp:
            return []
        # live-verified 2026-06-12: response is a DICT whose time_series holds
        # 5-minute Wh buckets; daily totals = per-local-day sums. One parser,
        # shared with get_energy_production.
        daily = daily_totals(calendar_series(resp))
        out = []
        for day in sorted(daily):
            d = daily[day]
            out.append({
                "timestamp": day,
                "soc_pct": None,
                "power_kw": None,
                "energy_charged_kwh": round(d["in"] / 1000, 3),
                "energy_discharged_kwh": round(d["out"] / 1000, 3),
                "solar_kwh": round(d["solar"] / 1000, 3),
                "temperature_c": None,
                "status": "ok",
            })
        return out

    # ── Alerts ──────────────────────────────────────────────────────

    def get_active_alerts(self, site_id: str) -> list[dict]:
        # Tesla Fleet API does not expose an alerts endpoint for energy sites
        return []

    # ── Internal helpers ────────────────────────────────────────────

    def _get_live_status(self) -> Optional[dict]:
        if not self._site_id:
            return None
        resp = self._api(f"/api/1/energy_sites/{self._site_id}/live_status")
        if resp and "response" in resp:
            return resp["response"]
        return None

    def _get_site_info(self) -> Optional[dict]:
        if not self._site_id:
            return None
        resp = self._api(f"/api/1/energy_sites/{self._site_id}/site_info")
        if not resp or "response" not in resp:
            return None
        r = resp["response"]
        return {
            "site_id": self._site_id,
            "name": r.get("site_name", "Tesla Site"),
            "capacity_kw": None,
            "lat": None,
            "lon": None,
            "timezone": "America/Los_Angeles",
            "status": "online",
        }


register_provider("tesla", TeslaProvider)
