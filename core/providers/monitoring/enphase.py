"""Enphase Enlighten API v4 monitoring adapter — implements MonitoringProvider ABC.

Uses the Enphase Enlighten API v4 (https://api.enphaseenergy.com/api/v4)
with OAuth2 bearer tokens + API key header on every request.

OAuth flow (R9 doc-verified):
  - Token endpoint: POST https://api.enphaseenergy.com/oauth/token
  - grant_type=refresh_token with client_id + client_secret
  - Access token ~1 hour (expires_in: 3600); refresh token ~1 month
  - REFRESH TOKEN ROTATION: always store the latest refresh_token from response
  - Rotated tokens persist via core/providers/monitoring/local_overlay.py, to the
    writable store (credentials/monitoring-tokens.json, or MONITORING_TOKEN_STORE).
    config/monitoring.local.json is the read-only seed only — it is mounted :ro in
    Docker, so writes there silently failed in the deployment that runs the agents.

Endpoints mapped (R9 doc-verified):
  - GET /api/v4/systems                        → list_sites
  - GET /api/v4/systems/{id}/summary           → get_site_status
  - GET /api/v4/systems/{id}/energy_lifetime   → get_energy_production
  - GET /api/v4/systems/{id}/devices           → get_inverter_data
  - get_active_alerts → [] (no alert list on basic/free plans; DECISIONS entry)

Rate limits: free "Watt" tier = 1,000 req/month. Daily 06:50 single pull is fine.
429 handler: log warning + skip, never crash the job (R6 spirit).

Graceful skip (R6): if ENPHASE_API_KEY / ENPHASE_REFRESH_TOKEN are absent,
all methods log a warning and return empty results.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, datetime, timedelta
from typing import Optional
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from core.providers.monitoring.base import MonitoringProvider
from core.providers.monitoring.capabilities import Capability
from core.providers.monitoring.errors import ProviderAuthError, ProviderError, ProviderUnavailable
from core.providers.monitoring.local_overlay import load_section, save_section
from core.providers.monitoring.factory import register_provider

log = logging.getLogger("enphase_provider")

# R9 doc-verified endpoints
API_BASE = "https://api.enphaseenergy.com/api/v4"
TOKEN_URL = "https://api.enphaseenergy.com/oauth/token"
# No LOCAL_OVERLAY constant here. Token paths belong to local_overlay — SEED_FILE
# for the read-only seed, store_path()/MONITORING_TOKEN_STORE for the writable
# store. A leftover module-level path here outlived its use and became a trap:
# tests/test_enphase_v4.py monkeypatched it to redirect a write to tmp_path, the
# patch had no effect once this module moved to save_section(), and the test's
# fake rotated token went into the real credentials/monitoring-tokens.json.


class EnphaseAdapter(MonitoringProvider):
    """Enphase Enlighten API v4 adapter (OAuth2 + API key).

    Credentials are injected via the constructor; ``from_env()`` builds the
    adapter from the ``ENPHASE_*`` environment variables (what the bare
    ``__init__`` used to do implicitly) and is what the factory falls back to
    when called with no kwargs, keeping the no-config callers working.
    """

    capabilities = frozenset({
        Capability.SITE_DISCOVERY,
        Capability.ENERGY_DAILY,
        Capability.ALERTS,   # pinned by live test; v4 basic plans return []
    })

    def __init__(
        self,
        api_key: str = "",
        client_id: str = "",
        client_secret: str = "",
        refresh_token: str = "",
        system_id: str = "",
        **_kwargs,
    ):
        # Kwarg wins; env is the fallback (SolarEdgeAdapter's pattern). A bare
        # EnphaseAdapter() behaves exactly as before — tests/test_enphase_v4.py
        # constructs it bare under patched env.
        # .strip(): whitespace-backstop secrets must read as absent — see the
        # matching comment in TeslaProvider.__init__ (same defect, same fix).
        self._api_key = api_key or os.environ.get("ENPHASE_API_KEY", "").strip()
        self._client_id = client_id or os.environ.get("ENPHASE_CLIENT_ID", "").strip()
        self._client_secret = client_secret or os.environ.get("ENPHASE_CLIENT_SECRET", "").strip()
        self._refresh_token = refresh_token or os.environ.get("ENPHASE_REFRESH_TOKEN", "").strip()
        self._system_id = system_id or os.environ.get("ENPHASE_SYSTEM_ID", "").strip()
        self._access_token: str = ""
        self._token_expiry: float = 0.0
        # Try loading persisted tokens from local overlay
        self._load_overlay()

    @classmethod
    def from_env(cls) -> "EnphaseAdapter":
        """Build from ENPHASE_* env vars (the bare-ctor behavior, named)."""
        return cls()

    # ── Provider metadata ───────────────────────────────────────────

    @property
    def provider_name(self) -> str:
        return "enphase"

    # ── Credential check ────────────────────────────────────────────

    def _has_credentials(self) -> bool:
        """True when we have enough to attempt an API call."""
        return bool(self._api_key and self._refresh_token)

    # ── Token persistence (local overlay only) ──────────────────────

    def _load_overlay(self):
        """Load persisted tokens; the store WINS over the env seed.

        Enphase rotates the refresh token on every use and only the persisted
        copy is updated, so ENPHASE_REFRESH_TOKEN is a one-time seed that goes
        stale after the first rotation. Preferring env meant every later run
        replayed a dead token and got a permanent 401 invalid_token — which read
        as "credentials revoked" while the working token sat in the store.
        """
        try:
            enphase = load_section("enphase")
            # Client credentials fill blanks only — they do not rotate, so a
            # deliberate operator export wins over a stale stored value (the
            # opposite precedence from the rotating tokens below). See the
            # matching note in TeslaProvider._load_overlay.
            if not self._api_key:
                self._api_key = (enphase.get("api_key") or "").strip()
            if not self._client_id:
                self._client_id = (enphase.get("client_id") or "").strip()
            if not self._client_secret:
                self._client_secret = (enphase.get("client_secret") or "").strip()
            if enphase.get("refresh_token"):
                self._refresh_token = enphase["refresh_token"]
            if enphase.get("access_token") and not self._access_token:
                self._access_token = enphase["access_token"]
                exp = enphase.get("token_expiry", 0)
                if exp > time.time():
                    self._token_expiry = exp
                else:
                    self._access_token = ""
        except Exception as exc:
            log.debug("Enphase overlay load skipped: %s", exc)

    def _save_overlay(self):
        """Persist the rotated refresh token to the writable token store."""
        values = {"refresh_token": self._refresh_token}
        if self._access_token:
            values["access_token"] = self._access_token
            values["token_expiry"] = self._token_expiry
        save_section("enphase", values)

    # ── OAuth2 token refresh ────────────────────────────────────────

    def _maybe_refresh(self) -> bool:
        """Refresh the access token if needed. Returns True if usable."""
        if self._access_token and time.time() < self._token_expiry:
            return True
        if not self._refresh_token or not self._client_id:
            return bool(self._access_token)
        try:
            # Enphase v4 token endpoint requires HTTP Basic (client_id:secret)
            # with grant_type/refresh_token as QUERY params — a JSON body 401s.
            import base64
            from urllib.parse import quote
            basic = base64.b64encode(
                f"{self._client_id}:{self._client_secret}".encode()).decode()
            req = Request(
                f"{TOKEN_URL}?grant_type=refresh_token"
                f"&refresh_token={quote(self._refresh_token, safe='')}",
                data=b"",
                headers={"Authorization": f"Basic {basic}"},
                method="POST",
            )
            with urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read())
            self._access_token = body.get("access_token", "")
            expires_in = body.get("expires_in", 3600)
            # Expiry BEFORE the save: it used to be set after _save_overlay(),
            # so every persisted access token carried token_expiry=0.0 and the
            # next run discarded it and spent a rotation re-fetching one.
            self._token_expiry = time.time() + expires_in - 60
            new_rt = body.get("refresh_token")
            if new_rt:
                self._refresh_token = new_rt
                self._save_overlay()
            log.info("Enphase token refreshed, expires in %ds", expires_in)
            return bool(self._access_token)
        except Exception as exc:
            log.warning("Enphase token refresh failed: %s", exc)
            return bool(self._access_token)

    # ── Low-level API call ──────────────────────────────────────────

    def _api_get(self, path: str, strict: bool = False) -> Optional[dict]:
        """Authenticated GET to v4 API with both Bearer + key headers.

        ``strict=True`` raises ``ProviderAuthError`` / ``ProviderUnavailable``
        instead of returning None (see TeslaProvider._api): an expired refresh
        chain used to log one WARNING and read exactly like a day with no data.
        """
        if not self._maybe_refresh():
            log.warning("Enphase API call skipped — no valid token")
            if strict:
                raise ProviderAuthError("Enphase: no valid access token")
            return None
        url = f"{API_BASE}{path}"
        req = Request(url, headers={
            "Authorization": f"Bearer {self._access_token}",
            "key": self._api_key,
        })
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except HTTPError as exc:
            if exc.code == 401:
                # Retry once after refresh
                if self._maybe_refresh():
                    req2 = Request(url, headers={
                        "Authorization": f"Bearer {self._access_token}",
                        "key": self._api_key,
                    })
                    try:
                        with urlopen(req2, timeout=30) as resp2:
                            return json.loads(resp2.read())
                    except Exception:
                        pass
                log.warning("Enphase API 401 on %s", path)
                if strict:
                    raise ProviderAuthError(
                        f"Enphase API 401 on {path} — refresh chain dead or token revoked") from exc
            elif exc.code == 429:
                retry_after = exc.headers.get("Retry-After", "unknown")
                log.warning("Enphase API rate limited (429) on %s, Retry-After=%s",
                            path, retry_after)
                if strict:
                    raise ProviderUnavailable(
                        f"Enphase API rate limited (429) on {path}") from exc
            else:
                log.warning("Enphase API HTTP %d on %s", exc.code, path)
                if strict:
                    if exc.code == 403:
                        raise ProviderAuthError(f"Enphase API 403 on {path}") from exc
                    raise ProviderUnavailable(f"Enphase API HTTP {exc.code} on {path}") from exc
            return None
        except URLError as exc:
            log.warning("Enphase API network error: %s", exc)
            if strict:
                raise ProviderUnavailable(f"Enphase API network error: {exc}") from exc
            return None

    # ── ABC method implementations ──────────────────────────────────

    def list_sites(self) -> list[dict]:
        if not self._has_credentials():
            log.info("Enphase list_sites skipped — no credentials")
            return []
        try:
            data = self._api_get("/systems")
            if not data:
                return []
            systems = data.get("systems", [])
            # If ENPHASE_SYSTEM_ID is set, filter to just that system
            if self._system_id:
                systems = [s for s in systems
                           if str(s.get("system_id")) == str(self._system_id)]
            return [{
                "site_id": str(s.get("system_id", "")),
                "name": s.get("name", ""),
                "capacity_kw": s.get("summary", {}).get("size_w", 0) / 1000,
                "lat": None,
                "lon": None,
                "timezone": s.get("timezone", "UTC"),
                "status": s.get("status", "unknown"),
            } for s in systems]
        except Exception as e:
            log.exception("Enphase list_sites failed: %s", e)
            return []

    def get_site_status(self, site_id: str) -> dict:
        if not self._has_credentials():
            return {"site_id": site_id, "status": "unknown",
                    "last_communication": None, "current_power_kw": None,
                    "today_energy_kwh": None}
        try:
            data = self._api_get(f"/systems/{site_id}/summary")
            if not data:
                return {"site_id": site_id, "status": "unknown",
                        "last_communication": None, "current_power_kw": None,
                        "today_energy_kwh": None}
            return {
                "site_id": site_id,
                "status": "online" if data.get("status") == "normal" else "offline",
                "last_communication": data.get("last_report_at"),
                "current_power_kw": data.get("current_power", 0) / 1000,
                "today_energy_kwh": data.get("energy_today", 0) / 1000,
            }
        except Exception as e:
            log.exception("Enphase get_site_status failed: %s", e)
            return {"site_id": site_id, "status": "error",
                    "last_communication": None, "current_power_kw": None,
                    "today_energy_kwh": None}

    def get_energy_production(self, site_id: str, start: date, end: date,
                              granularity: str = "daily") -> list[dict]:
        """Fetch energy_lifetime and derive daily production via differencing.

        v4 /energy_lifetime returns an array of cumulative Wh per day since
        system installation. We slice to the requested date range and compute
        daily kWh by differencing consecutive values.
        """
        if not self._has_credentials():
            return []
        try:
            # v4 energy_lifetime endpoint
            data = self._api_get(f"/systems/{site_id}/energy_lifetime", strict=True)
            if not data:
                return []
            # Response: {"system_id": N, "start_date": "YYYY-MM-DD",
            #            "end_date": "YYYY-MM-DD", "meter readings are ...",
            #            "production": [cumulative Wh per day from start_date]}
            production = data.get("production", [])
            start_date_str = data.get("start_date", "")
            if not production or not start_date_str:
                return []

            # v4 energy_lifetime "production" is a DAILY Wh series (one value
            # per day since start_date), NOT cumulative — verified against a
            # live system (the raw values were a plausible day's energy each;
            # the old differencing produced garbage like 0.0/11.8).
            start_dt = datetime.strptime(start_date_str, "%Y-%m-%d").date()
            out = []
            for i, wh in enumerate(production):
                day = start_dt + timedelta(days=i)
                if day < start or day > end:
                    continue
                out.append({
                    "timestamp": day.isoformat(),
                    "energy_kwh": round(max(wh or 0, 0) / 1000, 3),
                    "peak_power_kw": None,
                    "irradiance_wh_m2": None,
                })
            return out
        except ProviderError:
            raise                       # typed failure: the caller must see it
        except Exception as e:
            log.exception("Enphase get_energy_production failed: %s", e)
            return []

    def get_inverter_data(self, site_id: str, start: datetime,
                          end: datetime) -> list[dict]:
        if not self._has_credentials():
            return []
        try:
            data = self._api_get(f"/systems/{site_id}/devices")
            if not data:
                return []
            devices = data.get("devices", []) or data.get("inverters", [])
            results = []
            for d in devices:
                results.append({
                    "inverter_id": str(d.get("serial_number", "")),
                    "timestamp": start.isoformat(),
                    "power_kw": None,
                    "voltage_v": None,
                    "current_a": None,
                    "frequency_hz": None,
                    "temperature_c": None,
                    "status": d.get("status", "unknown"),
                })
            return results
        except Exception as e:
            log.exception("Enphase get_inverter_data failed: %s", e)
            return []

    def get_active_alerts(self, site_id: str) -> list[dict]:
        """Enphase v4 has no dedicated alerts endpoint on basic/free plans.

        The summary endpoint's status field (normal/warning/error) is the
        closest signal. A dedicated alert list requires a higher API plan.
        See DECISIONS.md for the rationale.
        """
        if not self._has_credentials():
            return []
        return []


register_provider("enphase", EnphaseAdapter)