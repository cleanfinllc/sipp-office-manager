#!/usr/bin/env python3
"""
ae_lib.py — AlsoEnergy API Access Library
==========================================
Provides async functions for authenticating, discovering hardware,
and fetching capacity factor data from the AlsoEnergy REST API.

Usage (as a library):
    from ae_lib import run_cf_report, SITE_NAMES

    inverters, cf_data, method, elapsed = await run_cf_report(
        date="2026-05-19",
        username="user@example.com",
        password="secret",
        debug=False,
    )
"""

import asyncio
import aiohttp
import json
import math
import os
import random
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

# ---------------------------------------------------------------------------
# Token cache — persist across process invocations to avoid repeated logins
# ---------------------------------------------------------------------------

_LIB_DIR   = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_LIB_DIR)))
TOKEN_CACHE_FILE = os.path.join(_REPO_ROOT, "credentials", "ae_token_cache.json")

# AlsoEnergy tokens ride the shared monitoring-tokens overlay so a rotation in
# a Cloud Run job survives the container (same store/secret Enphase/Tesla/SMA
# use). On cloud there is no local file, so the overlay — which merges seed →
# cloud secret → writable store and writes back to the secret — is the only
# persistence that endures. The legacy file stays as a local fallback.
from core.providers.monitoring.local_overlay import load_section, save_section

_OVERLAY_SECTION = "alsoenergy"

# In-memory cache (fast path within a single process)
_token_mem: dict = {}

def _load_token_cache() -> dict:
    """Load the full cache dict from memory, the overlay, or file. Returns {}."""
    now = time.time()
    # In-memory first
    if _token_mem.get("access_token") and now < _token_mem.get("expires_at", 0) - 60:
        return _token_mem
    # Overlay (cloud secret + writable store) — the canonical source on any
    # runtime. On cloud, the file does not exist, so this is the only place a
    # persisted access token can come from.
    overlay = load_section(_OVERLAY_SECTION)
    if overlay.get("access_token"):
        _token_mem.update(overlay)
        return overlay
    # Legacy file cache (local-only fallback for older checkouts)
    try:
        if os.path.exists(TOKEN_CACHE_FILE):
            with open(TOKEN_CACHE_FILE) as f:
                cache = json.load(f)
            if cache.get("access_token"):
                _token_mem.update(cache)
                return cache
    except Exception:
        pass
    return {}

def _save_token_cache(data: dict) -> None:
    """Persist token data to in-memory, the overlay (→ cloud on cloud runs), and file."""
    _token_mem.update(data)
    # Overlay write handles cloud write-back on cloud runs. Never raises.
    try:
        save_section(_OVERLAY_SECTION, data)
    except Exception:
        pass  # Non-fatal
    # Legacy file write retained so older local consumers that read the file
    # directly keep working on this checkout.
    try:
        os.makedirs(os.path.dirname(TOKEN_CACHE_FILE), exist_ok=True)
        with open(TOKEN_CACHE_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass  # Non-fatal

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URL = "https://api.alsoenergy.com"

# The tenant's site set is CONFIG, not code: site ids, the non-Pacific time
# zones and the PDF-name keywords used to live here as literals, which put
# every school, city and customer site name in the tracked tree. They are read
# from ae-site-config.json — config/local/modules/om-manager/ first (real,
# gitignored), then the tracked template in modules/om-manager/ (synthetic).
def _load_site_config() -> dict:
    from core.config_loader import module_config_path
    try:
        with open(module_config_path("om-manager", "ae-site-config.json"),
                  encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


_SITE_CONFIG = _load_site_config()

# The bootstrap poll list; _sync_site_ids() replaces it with the live /sites
# list once real names are loaded.
SITE_IDS = [int(s) for s in _SITE_CONFIG.get("site_ids") or []]

# Timezone routing — every site not on America/Los_Angeles.
_SITE_TZ = {int(k): v for k, v in (_SITE_CONFIG.get("site_timezones") or {}).items()}
CDT_SITES         = {sid for sid, tz in _SITE_TZ.items() if tz == "America/Chicago"}
PUERTO_RICO_SITES = {sid for sid, tz in _SITE_TZ.items() if tz == "America/Puerto_Rico"}

# Lower-case fragments of the names PDF reports use, for match_site_name_to_id.
_PDF_KEYWORDS = {str(k).lower(): int(v)
                 for k, v in (_SITE_CONFIG.get("pdf_keywords") or {}).items()}

# Placeholder names only — never written into incident_tracker (see
# _SITE_NAMES_REAL). Real names come from the cache / the /sites endpoint.
_FALLBACK_SITE_NAMES = {sid: f"Site {sid}" for sid in SITE_IDS}

# ---------------------------------------------------------------------------
# Site names — loaded from cache, never hardcoded
# ---------------------------------------------------------------------------
#
# The names above are open-source placeholders ("City of Entity2 - ..."). Using
# them at runtime silently wrote fake site names into incident_tracker and broke
# every name->id lookup. Real names come from the AlsoEnergy /sites endpoint and
# are cached to a gitignored file.
#
#   read : config/local/modules/om-manager/ae-sites-cache.json  (seed, :ro in Docker)
#          then credentials/ae-sites-cache.json                 (writable store)
#   write: the store (AE_SITES_CACHE overrides)

_SITES_SEED  = os.path.join(_REPO_ROOT, "config", "local", "modules",
                            "om-manager", "ae-sites-cache.json")
_SITES_STORE = os.environ.get("AE_SITES_CACHE") or os.path.join(
    _REPO_ROOT, "credentials", "ae-sites-cache.json")


def _read_site_cache(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        return {int(k): str(v) for k, v in (raw.get("sites") or raw).items()}
    except Exception:
        return {}


# True once SITE_NAMES holds REAL names (a cache file was read, or /sites
# answered in this process). False means SITE_NAMES is the open-source
# placeholder list — which must never be written into incident_tracker.
_SITE_NAMES_REAL = False


def load_site_names() -> dict:
    """siteId -> real site name, cache-first, falling back to placeholders."""
    global _SITE_NAMES_REAL
    names = dict(_FALLBACK_SITE_NAMES)
    cached: dict = {}
    for path in (_SITES_SEED, _SITES_STORE):     # store wins
        cached.update(_read_site_cache(path))
    names.update(cached)
    _SITE_NAMES_REAL = bool(cached)
    return names


def site_names_are_real() -> bool:
    """False when SITE_NAMES is only the sanitized placeholder list."""
    return _SITE_NAMES_REAL


def save_site_names(names: dict) -> bool:
    """Persist the live site list. False when the target isn't writable."""
    try:
        os.makedirs(os.path.dirname(_SITES_STORE), exist_ok=True)
        with open(_SITES_STORE, "w", encoding="utf-8") as f:
            json.dump({"_note": "Auto-refreshed from AlsoEnergy /sites. Gitignored.",
                       "sites": {str(k): v for k, v in sorted(names.items())}}, f, indent=2)
        return True
    except OSError:
        return False


async def refresh_site_names(session, username: str, password: str) -> dict:
    """Fetch the authoritative site list from AlsoEnergy and cache it."""
    tok = await get_or_refresh_token(session, username, password)
    access = tok["access_token"] if isinstance(tok, dict) else tok
    async with session.get(f"{BASE_URL}/sites",
                           headers={"Authorization": f"Bearer {access}"},
                           timeout=aiohttp.ClientTimeout(total=60)) as resp:
        resp.raise_for_status()
        payload = json.loads(await resp.text())
    items = payload.get("items") or payload.get("sites") or (
        payload if isinstance(payload, list) else [])
    live = {int(i.get("siteId") or i.get("id")): (i.get("siteName") or i.get("name"))
            for i in items if (i.get("siteId") or i.get("id"))}
    if live:
        global _SITE_NAMES_REAL
        save_site_names(live)
        _SITE_NAMES_REAL = True
        # Mutate IN PLACE — never rebind. ``from ... import SITE_NAMES``
        # (cf_report_lib, backfill-inverter-cf) holds the dict object itself,
        # so a rebind left every CF-feed site name on the open-source
        # placeholders ("Entity7") wherever no cache file existed at import —
        # i.e. on every Cloud Run execution since the 2026-08-14 cutover.
        SITE_NAMES.clear()
        SITE_NAMES.update(live)
        _rebuild_name_map()
        _sync_site_ids()
    return live


def site_cache_age_days() -> float:
    """Age of the cached site list in days; inf when absent."""
    try:
        return (time.time() - os.path.getmtime(_SITES_STORE)) / 86400.0
    except OSError:
        return float("inf")


async def maybe_refresh_site_names(session, username: str, password: str,
                                   max_age_days: float = 7.0) -> None:
    """Refresh the cached site list when stale.

    A failure is not fatal while a cache holding REAL names was loaded — a stale
    cache still names sites correctly. With no cache at all (Cloud Run starts
    with none) the only names available are the open-source placeholders, and a
    run on those writes "Entity7"-style names into incident_tracker; so a failed
    refresh then RAISES :class:`ProviderUnavailable` and every fetch that calls
    this fails with it instead of proceeding on fake names.
    """
    if site_cache_age_days() <= max_age_days and _SITE_NAMES_REAL:
        return
    try:
        await refresh_site_names(session, username, password)
    except Exception as exc:
        if _SITE_NAMES_REAL:
            print(f"  [sites] cache refresh skipped: {type(exc).__name__}: {exc}")
            return
        from core.providers.monitoring.errors import ProviderUnavailable
        raise ProviderUnavailable(
            "AlsoEnergy /sites refresh failed and no site-name cache was ever "
            f"loaded; refusing to run on placeholder names ({type(exc).__name__}: {exc})"
        ) from exc


SITE_NAMES = load_site_names()


def _sync_site_ids() -> None:
    """Make SITE_IDS follow the live /sites list (mutated in place).

    The hardcoded list is only a bootstrap: a site added in PowerTrack was never
    polled and a retired one 404'd forever. Applies only once real names are
    loaded — never derive the polled set from the placeholder list.
    """
    if _SITE_NAMES_REAL and SITE_NAMES:
        live_ids = sorted(SITE_NAMES)
        if live_ids != SITE_IDS:
            SITE_IDS[:] = live_ids


_sync_site_ids()


def _normalize_site_name(name: str) -> str:
    """Casefold and unify dash/space variants.

    AlsoEnergy mixes en-dashes into site names ("City of Riverton – Service
    Yard") while the DB and PDFs use plain hyphens, so an exact match fails on
    a character nobody can see.
    """
    if not name:
        return ""
    out = name.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    return " ".join(out.lower().split())


# Reverse lookup: normalized site name -> siteId
_SITE_NAME_MAP: dict = {}


def _rebuild_name_map() -> None:
    _SITE_NAME_MAP.clear()
    for _sid, _sname in SITE_NAMES.items():
        _SITE_NAME_MAP[_normalize_site_name(_sname)] = _sid


_rebuild_name_map()

C512 = "C512"

#: AlsoEnergy caps CONCURRENT requests per account and answers the excess with
#: ``HTTP 429: Concurrent request limit exceeded. You have 16 concurrent
#: requests, limit is 12`` (first seen 2026-11-13; 40-44 refusals on every
#: daily O&M run after it, so ~11 sites' alerts and ~15 sites' capacity factor
#: went unread). The pool was 30, so a 27-site gather fired all at once. One
#: aiohttp connection carries one request at a time, so the pool size IS the
#: concurrency; 8 leaves headroom for another consumer of the same account
#: (the case-agent poll, the PowerTrack MCP), and _retry_rate_limited absorbs
#: the 429 that headroom cannot prevent.
MAX_CONNECTIONS = 8
REQUEST_TIMEOUT = 180
#: Retries for a 429 before the response is handed to the caller, which then
#: reports the site as not polled — never as "no alerts".
RATE_LIMIT_RETRIES = 4
_RETRY_DELAY_CAP_S = 30.0


def _retry_delay(retry_after: Optional[str], attempt: int) -> float:
    """Seconds to wait before retry ``attempt`` (0-based): the server's
    Retry-After when it sends a number, else 2, 4, 8, 16 s with jitter so the
    refused requests do not return in lockstep. Capped either way."""
    try:
        if retry_after is not None:
            return max(0.0, min(float(retry_after), _RETRY_DELAY_CAP_S))
    except ValueError:
        pass
    return min(2.0 ** (attempt + 1), _RETRY_DELAY_CAP_S) * random.uniform(0.75, 1.25)


async def _retry_rate_limited(request, handler):
    """aiohttp client middleware: re-send a request AlsoEnergy refused with 429."""
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        resp = await handler(request)
        if resp.status != 429 or attempt == RATE_LIMIT_RETRIES:
            return resp
        delay = _retry_delay(resp.headers.get("Retry-After"), attempt)
        resp.release()
        await asyncio.sleep(delay)
    return resp  # pragma: no cover — the loop always returns


def new_session(timeout: float = REQUEST_TIMEOUT) -> aiohttp.ClientSession:
    """The ONE way to open a session to AlsoEnergy: bounded pool + 429 retry.

    Every session in this module and the driver comes from here, so the
    concurrency cap cannot be bypassed by a call site that builds its own
    connector (all five did, each with the old limit of 30).
    """
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=MAX_CONNECTIONS, ttl_dns_cache=300),
        timeout=aiohttp.ClientTimeout(total=timeout),
        middlewares=(_retry_rate_limited,),
    )

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

async def _post_token(session: aiohttp.ClientSession, payload: dict) -> dict:
    """POST /Auth/token with form data; returns parsed JSON or raises."""
    url = f"{BASE_URL}/Auth/token"
    async with session.post(url, data=payload) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"Auth failed [{resp.status}]: {body[:300]}")
        return await resp.json(content_type=None)

def _parse_token_response(data: dict) -> dict:
    """Extract and cache token fields from an auth response dict."""
    access_token = data.get("access_token") or data.get("AccessToken")
    if not access_token:
        raise RuntimeError(f"Auth response missing access_token: {data}")
    expires_in = int(data.get("expires_in", 3600))
    cache = {
        "access_token": access_token,
        "expires_at": time.time() + expires_in,
    }
    refresh_token = data.get("refresh_token") or data.get("RefreshToken")
    if refresh_token:
        cache["refresh_token"] = refresh_token
    _save_token_cache(cache)
    return cache

async def get_token(
    session: aiohttp.ClientSession,
    username: str,
    password: str,
) -> str:
    """Password grant — authenticate and return access token. Saves to cache."""
    data = await _post_token(session, {
        "grant_type": "password",
        "username": username,
        "password": password,
    })
    return _parse_token_response(data)["access_token"]

async def refresh_token(
    session: aiohttp.ClientSession,
    stored_refresh_token: str,
) -> str:
    """Refresh grant — exchange refresh token for a new access token."""
    data = await _post_token(session, {
        "grant_type": "refresh_token",
        "refresh_token": stored_refresh_token,
    })
    return _parse_token_response(data)["access_token"]

async def get_or_refresh_token(
    session: aiohttp.ClientSession,
    username: str,
    password: str,
    force: bool = False,
) -> str:
    """
    Return a valid access token using the least-privileged path:
      1. Valid cached access token  → return it (no network call)
      2. Stored refresh token       → exchange it (no password needed)
      3. Password grant             → full login (one-time per account lockout period)

    force=True skips both the cached access token AND the refresh token and does a
    full password grant. Used after a server-side 401, where the whole token family
    may be revoked (so a cached/refresh token would just yield another dead token).
    """
    now = time.time()
    cache = _load_token_cache()

    # 1. Access token still valid
    if not force and cache.get("access_token") and now < cache.get("expires_at", 0) - 60:
        print("  [auth] Using cached access token")
        return cache["access_token"]

    # 2. Try refresh token
    rt = cache.get("refresh_token")
    if rt and not force:
        try:
            print("  [auth] Refreshing access token (no password needed)...")
            return await refresh_token(session, rt)
        except RuntimeError as exc:
            print(f"  [auth] Refresh failed ({exc}) — falling back to password auth")

    # 3. Password grant (first time, after refresh token expires, or forced)
    print("  [auth] Authenticating with username/password...")
    return await get_token(session, username, password)

async def _ensure_valid_token(
    session: aiohttp.ClientSession,
    username: str,
    password: str,
    token: Optional[str] = None,
) -> str:
    """Return an access token proven valid against the live API.

    A cached token can pass the local expiry check yet be revoked server-side
    (e.g. another process re-authenticated the AE account), making every request
    401 — the failure mode where the pipeline 'runs' but on stale data. Probe one
    cheap authenticated endpoint; on 401 force a fresh password-grant token so the
    run doesn't proceed against a dead token.
    """
    if not token:
        token = await get_or_refresh_token(session, username, password)
    probe_url = f"{BASE_URL}/Sites/{SITE_IDS[0]}/Alerts"
    try:
        async with session.get(
            probe_url, headers={"Authorization": f"Bearer {token}"}
        ) as resp:
            await resp.read()
            if resp.status != 401:
                return token
    except Exception as exc:
        print(f"  [auth] Token probe error ({exc}) — forcing re-auth")
    print("  [auth] Cached token rejected (401) — forcing re-auth")
    return await get_or_refresh_token(session, username, password, force=True)

def get_token_sync(
    username: str,
    password: str,
    token: Optional[str] = None,
) -> str:
    """Synchronous, API-validated AE access token for non-async callers.

    Routes synchronous consumers (infra-check, meter-trueup) through the SAME
    token cache + refresh path as om_manager, so they reuse one token instead of
    each doing an independent password grant — AlsoEnergy revokes prior tokens on
    a new password login, so independent grants make the agents invalidate each
    other's tokens (the run #427 thrashing). Returns a token proven valid against
    the API (self-heals on 401). The access token doubles as the PowerTrack REST
    bearer (same api.alsoenergy.com host).
    """
    async def _run() -> str:
        async with new_session() as session:
            return await _ensure_valid_token(session, username, password, token)
    return asyncio.run(_run())

# ---------------------------------------------------------------------------
# Hardware Discovery
# ---------------------------------------------------------------------------

async def fetch_site_hardware(
    session: aiohttp.ClientSession,
    token: str,
    site_id: int,
) -> tuple[int, list]:
    """GET /Sites/{siteId}/Hardware -> (siteId, raw_response)."""
    url = f"{BASE_URL}/Sites/{site_id}/Hardware"
    params = {
        "includeDeviceConfig": "true",
        "includeArchivedFields": "true",
    }
    headers = {"Authorization": f"Bearer {token}"}
    async with session.get(url, params=params, headers=headers) as resp:
        if resp.status != 200:
            body = await resp.text()
            _raise_for_status(f"site {site_id} hardware", resp.status, body)
        return site_id, await resp.json(content_type=None)


def _raise_for_status(what: str, status: int, body: str = "") -> None:
    """Turn a non-200 into a typed failure (design decision D2).

    These used to be a printed WARNING plus ``[]`` / ``None``, so a 401 read
    exactly like "this site has no hardware" / "the meter served nothing" and a
    caller's own "every fetch failed" guard (meter true-up's) could never trip.
    """
    from core.providers.monitoring.errors import ProviderAuthError, ProviderUnavailable
    msg = f"AlsoEnergy {what} -> HTTP {status}: {str(body)[:200]}"
    if status in (401, 403):
        raise ProviderAuthError(msg)
    raise ProviderUnavailable(msg)

_RATED_KW_KEYS = (
    "ratedAcPower", "ratedKW", "ratedKw", "nameplate",
    "acCapacityKw", "dcCapacityKw", "ratedPower", "maxPower",
    "peakPower", "capacity", "acKw", "systemSize",
)

def _extract_rated_kw(device: dict) -> Optional[float]:
    """Extract rated kW from device config, trying multiple paths."""
    def _coerce(val) -> Optional[float]:
        try:
            v = float(val)
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None

    # Path 1: device["config"]["inverterConfig"][0][<key>]
    config = device.get("config")
    if isinstance(config, dict):
        inv_cfg = config.get("inverterConfig")
        if isinstance(inv_cfg, list):
            for item in inv_cfg:
                if isinstance(item, dict):
                    for key in _RATED_KW_KEYS:
                        v = _coerce(item.get(key))
                        if v is not None:
                            return v
        elif isinstance(inv_cfg, dict):
            for key in _RATED_KW_KEYS:
                v = _coerce(inv_cfg.get(key))
                if v is not None:
                    return v
        # Try direct config keys
        for key in _RATED_KW_KEYS:
            v = _coerce(config.get(key))
            if v is not None:
                return v

    # Path 2: device["inverterConfig"] directly
    inv_cfg = device.get("inverterConfig")
    if isinstance(inv_cfg, list):
        for item in inv_cfg:
            if isinstance(item, dict):
                for key in _RATED_KW_KEYS:
                    v = _coerce(item.get(key))
                    if v is not None:
                        return v
    elif isinstance(inv_cfg, dict):
        for key in _RATED_KW_KEYS:
            v = _coerce(inv_cfg.get(key))
            if v is not None:
                return v

    # Path 3: top-level device keys
    for key in _RATED_KW_KEYS:
        v = _coerce(device.get(key))
        if v is not None:
            return v

    return None

def _unwrap_device_list(site_id: int, devices, debug: bool = False) -> Optional[list]:
    """Hardware responses arrive as a list or a dict wrapper; return the list
    or None when the shape is unrecognized."""
    if isinstance(devices, dict):
        for key in ("devices", "hardware", "items", "results", "value", "data"):
            if key in devices and isinstance(devices[key], list):
                return devices[key]
        vals = list(devices.values())
        if vals and isinstance(vals[0], list):
            return [item for sub in vals if isinstance(sub, list) for item in sub]
        if debug:
            print(f"  WARNING: site {site_id} -- unexpected dict, keys: {list(devices.keys())[:10]}")
        return None
    if not isinstance(devices, list):
        if debug:
            print(f"  WARNING: site {site_id} -- expected list, got {type(devices).__name__}")
        return None
    return devices


def parse_site_devices(site_id: int, devices: list) -> tuple[list[dict], list[dict]]:
    """Normalize one site's hardware list into (inverters, meters).

    THE one definition of AE device parsing — discover_inverters and the
    AlsoEnergyDriver both consume it (a rule written twice is how three
    om_db tables ended up in the wrong schema file). Inverter dicts are
    exactly the shape discover_inverters has always returned:
        {hardwareId, siteId, deviceType, ratedKw, energyField, name, stringId}
    Meter dicts (functionCode 'PM', the revenue meters meter-trueup reads):
        {hardwareId, siteId, deviceType, energyField, name}
    """
    inverters: list[dict] = []
    meters: list[dict] = []
    for device in devices:
        if not isinstance(device, dict):
            continue
        fc = device.get("functionCode")
        hw_id = device.get("hardwareId") or device.get("id")
        if hw_id is None:
            continue

        if fc == "PV":
            # Resolve siteId from stringId
            assigned_site = site_id
            string_id = device.get("stringId", "")
            if "_S" in string_id:
                try:
                    sid_part = string_id.split("_S")[1].split("_")[0]
                    assigned_site = int(sid_part)
                except (ValueError, IndexError):
                    pass

            # Energy field: resolve actual casing from fieldsArchived (API is case-sensitive)
            fields_archived = device.get("fieldsArchived", [])
            fields_lower = {f.lower(): f for f in fields_archived}
            if assigned_site in CDT_SITES:
                energy_field = fields_lower.get("kwhnet", "KWHnet")
            else:
                energy_field = fields_lower.get("kwhac", "KwhAC")

            inverters.append({
                "hardwareId": hw_id,
                "siteId": assigned_site,
                "deviceType": device.get("deviceType", "Unknown"),
                "ratedKw": _extract_rated_kw(device),
                "energyField": energy_field,
                "name": device.get("name", ""),
                "stringId": string_id,
            })
        elif fc == "PM":
            # Revenue meter: prefer net, then delivered, then plain KWH —
            # the same precedence fetch_meter_readings established.
            fields_archived = device.get("fieldsArchived", [])
            fields_lower = {f.lower(): f for f in fields_archived}
            energy_field = (fields_lower.get("kwhnet")
                            or fields_lower.get("kwhdel")
                            or fields_lower.get("kwh"))
            meters.append({
                "hardwareId": hw_id,
                "siteId": site_id,
                "deviceType": device.get("deviceType", "Meter"),
                "energyField": energy_field,
                "name": device.get("name", ""),
            })
    return inverters, meters


class InverterList(list):
    """Discovered inverters plus the sites whose hardware could not be read.

    ``failed_sites`` maps site id -> reason. A list subclass so existing
    consumers (backfill, tests) are unchanged; the CF feed reads it to report a
    PARTIAL day instead of counting it as complete.
    """

    def __init__(self, items=(), failed_sites=None):
        super().__init__(items)
        self.failed_sites = dict(failed_sites or {})


async def discover_inverters(
    session: aiohttp.ClientSession,
    token: str,
    debug: bool = False,
) -> list[dict]:
    """
    Fetch hardware for all 27 sites in parallel.

    Returns a flat list of inverter dicts:
        {hardwareId, siteId, deviceType, ratedKw, energyField,
         name, stringId}
    """
    site_ids = list(SITE_IDS)
    tasks = [fetch_site_hardware(session, token, sid) for sid in site_ids]
    raw_results = await asyncio.gather(*tasks, return_exceptions=True)

    seen: dict[int, dict] = {}
    failed_sites: dict[int, str] = {}
    _first_pv_device: Optional[dict] = None

    for site_id, result in zip(site_ids, raw_results):
        if isinstance(result, Exception):
            print(f"  WARNING: site {site_id} hardware fetch raised: {result}")
            failed_sites[site_id] = f"{type(result).__name__}: {result}"
            continue
        _, devices = result if isinstance(result, tuple) else (site_id, result)

        devices = _unwrap_device_list(site_id, devices, debug)
        if devices is None:
            failed_sites[site_id] = "unreadable hardware response"
            continue

        if _first_pv_device is None:
            for d in devices:
                if isinstance(d, dict) and d.get("functionCode") == "PV":
                    _first_pv_device = d
                    break

        site_inverters, _ = parse_site_devices(site_id, devices)
        for inv in site_inverters:
            if inv["hardwareId"] not in seen:
                seen[inv["hardwareId"]] = inv

    inverters = InverterList(
        sorted(seen.values(), key=lambda x: (x["siteId"], x["hardwareId"])),
        failed_sites)

    if debug:
        print(f"\n--- Hardware discovery: {len(inverters)} inverters ---")
        no_kw = sum(1 for i in inverters if i["ratedKw"] is None)
        print(f"  ratedKw missing: {no_kw}/{len(inverters)}")
        for inv in inverters[:5]:
            print(f"  {inv}")
        if len(inverters) > 5:
            print(f"  ... (+{len(inverters)-5} more)")
        # Print config structure for first PV device seen (rated_kw diagnosis)
        if _first_pv_device:
            d = _first_pv_device
            cfg = d.get("config")
            print(f"\n  [debug] first PV device ({d.get('hardwareId')}) config keys: "
                  f"{list(cfg.keys()) if isinstance(cfg, dict) else type(cfg).__name__}")
            inv_cfg = cfg.get("inverterConfig") if isinstance(cfg, dict) else None
            print(f"  [debug] inverterConfig type: {type(inv_cfg).__name__}")
            if isinstance(inv_cfg, list) and inv_cfg:
                print(f"  [debug] inverterConfig[0] keys: {list(inv_cfg[0].keys())}")
            elif isinstance(inv_cfg, dict):
                print(f"  [debug] inverterConfig keys: {list(inv_cfg.keys())}")
            print(f"  [debug] fieldsArchived: {d.get('fieldsArchived', [])[:10]}")
            print(f"  [debug] fields:         {d.get('fields', [])[:10]}")

    return inverters

# ---------------------------------------------------------------------------
# C512 — Custom Chart CapacityFactor (primary)
# ---------------------------------------------------------------------------

async def query_c512(
    session: aiohttp.ClientSession,
    token: str,
    hw_ids: list[int],
    target_date: str,
    debug: bool = False,
) -> Optional[dict[int, float]]:
    """
    GET /Charts/Custom/C512/Data -> {hardwareId: cf_pct} or None.
    """
    next_date = (date.fromisoformat(target_date) + timedelta(days=1)).isoformat()
    url = f"{BASE_URL}/Charts/Custom/{C512}/Data"
    headers = {"Authorization": f"Bearer {token}"}

    time_windows = [
        (f"{target_date}T12:00:00", f"{next_date}T12:00:00"),
        (f"{target_date}T00:00:00", f"{next_date}T00:00:00"),
    ]

    hw_str = ",".join(str(h) for h in hw_ids)

    for start_time, end_time in time_windows:
        params = {
            "hardwareIds": hw_str,
            "startTime": start_time,
            "endTime": end_time,
            "binSize": "BinDay",
            "aggregationMode": "Individual",
        }
        print(f"  C512 attempt: startTime={start_time} endTime={end_time}")

        async with session.get(url, params=params, headers=headers) as resp:
            status = resp.status
            body_text = await resp.text()

            if debug:
                print(f"\n--- C512 raw response [HTTP {status}] (first 1000 chars) ---")
                print(body_text[:1000])
                print("---\n")

            if status == 500:
                print("  >> HTTP 500 (server error) -- trying next window...")
                continue
            if status == 400:
                print(f"  >> HTTP 400: {body_text[:300]}")
                continue
            if status != 200:
                print(f"  >> HTTP {status}: {body_text[:300]}")
                continue

            try:
                data = json.loads(body_text)
            except json.JSONDecodeError as e:
                print(f"  >> JSON parse error: {e} -- body: {body_text[:200]}")
                continue

            result = _parse_c512_response(data, debug=debug)
            if result:
                print(f"  >> C512 returned {len(result)} values OK")
                return result
            else:
                print("  >> C512 returned 200 but no parseable data")
                return result

    print("  >> All C512 attempts failed -- will use BinData v2 fallback")
    return None

def _parse_c512_response(data, debug: bool = False) -> dict[int, float]:
    """Parse C512 response into {hardwareId: cf_pct}."""
    results: dict[int, float] = {}

    # Shape A: {"info": [...], "items": [...]}
    if isinstance(data, dict) and "info" in data and "items" in data:
        hw_to_idx = {
            entry["hardwareId"]: entry["dataIndex"]
            for entry in data.get("info", [])
            if "hardwareId" in entry and "dataIndex" in entry
        }
        items = data.get("items", [])
        if items:
            row = items[0].get("data", [])
            for hw_id, idx in hw_to_idx.items():
                if idx < len(row) and row[idx] is not None:
                    results[int(hw_id)] = float(row[idx])
        if results:
            return results

    # Shape B: flat list [{hardwareId, value}]
    if isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict):
                hw_id = entry.get("hardwareId") or entry.get("HardwareId")
                val = entry.get("value") or entry.get("Value") or entry.get("data") or entry.get("Data")
                if hw_id is not None and val is not None:
                    try:
                        results[int(hw_id)] = float(val)
                    except (ValueError, TypeError):
                        pass
        if results:
            return results

    # Shape C: dict keyed by hardwareId string
    if isinstance(data, dict):
        for key, val in data.items():
            try:
                hw_id = int(key)
            except (ValueError, TypeError):
                continue
            if isinstance(val, (int, float)):
                results[hw_id] = float(val)
            elif isinstance(val, dict):
                for bin_key, bin_val in val.items():
                    if isinstance(bin_val, list) and bin_val:
                        inner = bin_val[0]
                        v = inner.get("value") or inner.get("data") if isinstance(inner, dict) else inner
                        if v is not None:
                            try:
                                results[hw_id] = float(v)
                            except (ValueError, TypeError):
                                pass
                            break
        if results:
            return results

    if debug and not results:
        print(f"  _parse_c512_response: unrecognized shape -- data[:200]: {str(data)[:200]}")

    return results

# ---------------------------------------------------------------------------
# BinData v2 fallback
# ---------------------------------------------------------------------------

async def query_bindata(
    session: aiohttp.ClientSession,
    token: str,
    inverters: list[dict],
    target_date: str,
    tz: str,
) -> dict[int, dict]:
    """
    POST /v2/Data/BinData -> {hardwareId: {"kWh": float, "cf": float}}.
    """
    next_date = (date.fromisoformat(target_date) + timedelta(days=1)).isoformat()
    url = f"{BASE_URL}/v2/Data/BinData"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    params = {
        "from": f"{target_date}T00:00:00",
        "to": f"{next_date}T00:00:00",
        "binSizes": "BinDay",
        "tz": tz,
    }

    fields = []
    for inv in inverters:
        if inv["energyField"]:
            fields.append({
                "hardwareId": inv["hardwareId"],
                "siteId": inv["siteId"],
                "fieldName": inv["energyField"],
                "function": "Diff",
            })

    if not fields:
        return {}

    async with session.post(url, params=params, json=fields, headers=headers) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"BinData v2 [{tz}] HTTP {resp.status}: {body[:300]}")
        data = await resp.json(content_type=None)

    info = data.get("info", [])
    items = data.get("items", [])
    hw_to_idx = {entry["hardwareId"]: entry["dataIndex"] for entry in info}

    results: dict[int, dict] = {}
    if items:
        row = items[0].get("data", [])
        inv_lookup = {inv["hardwareId"]: inv for inv in inverters}
        for hw_id, idx in hw_to_idx.items():
            # A missing bin is UNKNOWN (None) — never 0.0, which downstream
            # reads as a dead inverter. rated_kw falls back to None so the
            # caller's own rated-kw chain (API -> registry) still applies.
            raw = row[idx] if idx < len(row) else None
            if raw is None:
                results[hw_id] = {"kWh": None, "cf": None}
                continue
            kwh = float(raw)
            inv = inv_lookup.get(hw_id, {})
            rated_kw = inv.get("ratedKw")
            if rated_kw and rated_kw > 0:
                cf = kwh / (rated_kw * 24) * 100
            else:
                cf = None
            results[hw_id] = {"kWh": kwh, "cf": cf}

    return results

async def query_meter_month(
    session: aiohttp.ClientSession,
    token: str,
    site_id: int,
    meters: list[dict],
    year: int,
    month: int,
    tz: str = "America/Los_Angeles",
) -> dict[int, Optional[float]]:
    """Monthly revenue-meter kWh via /v2/Data/BinData (Diff over BinMonth).

    One request per meter → {hardwareId: kwh|None}. None means the meter
    served no data for the month — UNKNOWN, never zero. Lifted from
    modules/meter-trueup/scripts/fetch_meter_readings.py::fetch_meter_kwh
    (live-verified 2026-06-12: Crestline May-2026 meter diff 71,480.25 ==
    billed invoice exactly), so both consumers share one definition.
    """
    if month == 12:
        end_dt = f"{year + 1}-01-01T00:00:00"
    else:
        end_dt = f"{year}-{month + 1:02d}-01T00:00:00"
    start_dt = f"{year}-{month:02d}-01T00:00:00"
    url = f"{BASE_URL}/v2/Data/BinData"
    headers = {"Authorization": f"Bearer {token}",
               "Content-Type": "application/json"}
    params = {"from": start_dt, "to": end_dt,
              "binSizes": "BinMonth", "tz": tz}

    results: dict[int, Optional[float]] = {}
    for m in meters:
        if not m.get("energyField"):
            results[m["hardwareId"]] = None
            continue
        payload = [{
            "siteId": site_id,
            "hardwareId": m["hardwareId"],
            "fieldName": m["energyField"],
            "function": "Diff",
        }]
        async with session.post(url, params=params, json=payload,
                                headers=headers) as resp:
            if resp.status != 200:
                body = await resp.text()
                _raise_for_status(f"BinMonth meter {m['hardwareId']}",
                                  resp.status, body)
            data = await resp.json(content_type=None)
        total, seen = 0.0, False
        for it in (data.get("items") or []):
            for val in (it.get("data") or []):
                if val is not None:
                    total += float(val)
                    seen = True
        results[m["hardwareId"]] = _plausible_meter_kwh(
            m["hardwareId"], round(total, 2)) if seen else None
    return results


def _plausible_meter_kwh(hardware_id, kwh: float) -> Optional[float]:
    """A monthly Diff of a cumulative register cannot be negative.

    A meter swap or a register reset makes the Diff go negative (new counter
    below the old one); that is not a measurement, so it is UNKNOWN. The upper
    bound needs the site's capacity, which this function does not know — the
    meter true-up applies it (``max_plausible_meter_kwh``).
    """
    if kwh < 0:
        print(f"  WARNING: meter {hardware_id} monthly Diff is {kwh} kWh "
              f"(register reset / meter swap?) — treated as unknown")
        return None
    return kwh


async def query_chart6(
    session: aiohttp.ClientSession,
    token: str,
    site_id: int,
    start: str,
    end: str,
) -> dict:
    """GET /Charts/6/Data ("Production and Expected") for one site.

    span=Custom with explicit T12:00 boundaries is required (other spans
    return metadata only); /Analytics/CustomChart 500s for all ids.
    Raises on non-200 — the caller decides what a failed site means.
    """
    url = f"{BASE_URL}/Charts/6/Data"
    params = {
        "siteId": site_id,
        "binSize": "BinDay",
        "span": "Custom",
        "startTime": f"{start}T12:00:00",
        "endTime": f"{end}T12:00:00",
    }
    headers = {"Authorization": f"Bearer {token}"}
    async with session.get(url, params=params, headers=headers) as resp:
        if resp.status != 200:
            body = (await resp.text())[:200]
            raise RuntimeError(f"Chart6 HTTP {resp.status}: {body}")
        return await resp.json(content_type=None)


def chart6_daily_series(payload: dict) -> list[dict]:
    """Per-day actual/expected/insolation from a Chart/6 payload.

    Shapes measured live 2026-08-12 (site 91008): "Expected output" and
    "Insolation" series carry points with a literal date string
    (``{"x": "8/9/2026", "y": "115.610"}``); inverter series carry
    ``{"value": "19.186", "categoryIndex": 0}`` with the 0-based index
    anchored at the x-axis ``minimum`` ("2026-08-09T00:00:00" in
    ``axes``). Negative inverter values (offline) clip to 0;
    a day with no data at all reports None, never a
    fabricated zero. Insolation converts Wh/m² → kWh/m².
    """
    from datetime import date as _date, timedelta as _td

    axes = payload.get("axes") or []
    base = None
    for ax in axes:
        if ax.get("axisType") == "DateTimeAxis" and ax.get("minimum"):
            base = _date.fromisoformat(str(ax["minimum"])[:10])
            break

    def _f(v):
        if v in (None, "null", "NaN", ""):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    days: dict[str, dict] = {}

    def _day(key: str) -> dict:
        return days.setdefault(key, {"timestamp": key, "actual_kwh": None,
                                     "expected_kwh": None,
                                     "irradiance_wh_m2": None,
                                     "insolation_kwh_m2": None})

    data = payload.get("data") or []
    for s in data:
        title = s.get("title", "")
        if title in ("Expected output", "Insolation"):
            for pt in s.get("points", []):
                y = _f(pt.get("y"))
                if y is None:
                    continue
                try:
                    m, d, yy = str(pt.get("x", "")).split("/")
                    key = f"{int(yy):04d}-{int(m):02d}-{int(d):02d}"
                except (ValueError, TypeError):
                    continue
                row = _day(key)
                if title == "Expected output":
                    row["expected_kwh"] = (row["expected_kwh"] or 0.0) + y
                else:
                    row["irradiance_wh_m2"] = (row["irradiance_wh_m2"] or 0.0) + y
                    row["insolation_kwh_m2"] = row["irradiance_wh_m2"] / 1000.0
        elif s.get("items"):
            if base is None:
                continue
            for it in s["items"]:
                v = _f(it.get("value"))
                if v is None:
                    continue
                idx = it.get("categoryIndex")
                if idx is None:
                    continue
                key = (base + _td(days=int(idx))).isoformat()
                row = _day(key)
                row["actual_kwh"] = (row["actual_kwh"] or 0.0) + max(0.0, v)

    return [days[k] for k in sorted(days)]


# ---------------------------------------------------------------------------
# Site name matching helper
# ---------------------------------------------------------------------------

def match_site_name_to_id(name: str) -> Optional[int]:
    """
    Match a PDF site name to a siteId using fuzzy matching.
    Returns siteId or None.
    """
    name_lower = _normalize_site_name(name)

    # Direct match
    if name_lower in _SITE_NAME_MAP:
        return _SITE_NAME_MAP[name_lower]

    # Partial match — check if any site name is contained in the name
    for sid, sname in SITE_NAMES.items():
        snorm = _normalize_site_name(sname)
        if snorm and (snorm in name_lower or name_lower in snorm):
            return sid

    # Keyword-based matching for PDF name variants (tenant config)
    keywords = _PDF_KEYWORDS
    for kw, sid in keywords.items():
        if kw in name_lower:
            return sid

    return None

# ---------------------------------------------------------------------------
# High-level entry point
# ---------------------------------------------------------------------------

async def run_cf_report(
    date_str: str,
    username: str,
    password: str,
    token: Optional[str] = None,
    fallback: bool = False,
    debug: bool = False,
) -> tuple[list[dict], dict[int, float], str, float]:
    """
    Run the full CF report pipeline.

    Returns:
        (inverters, cf_data, method, elapsed_seconds)
        - inverters: list of inverter dicts
        - cf_data: {hardwareId: cf_pct}
        - method: "C512 custom chart" or "BinData v2 + manual CF"
        - elapsed: seconds elapsed
    """
    t0 = time.perf_counter()

    async with new_session() as session:

        # Wave 1: Auth
        if not token:
            token = await get_or_refresh_token(session, username, password)
        print(f"[{time.perf_counter()-t0:.1f}s] Auth OK")

        # Wave 2: Hardware discovery
        print(f"[{time.perf_counter()-t0:.1f}s] Hardware discovery ({len(SITE_IDS)} sites)...")
        inverters = await discover_inverters(session, token, debug=debug)
        hw_ids = [inv["hardwareId"] for inv in inverters]
        print(f"[{time.perf_counter()-t0:.1f}s] Found {len(inverters)} inverters")

        # Wave 3: CF data
        cf_data: dict[int, float] = {}
        method = "unknown"

        if not fallback:
            print(f"[{time.perf_counter()-t0:.1f}s] Querying C512 CapacityFactor...")
            c512_result = await query_c512(session, token, hw_ids, date_str, debug=debug)

            if c512_result is not None and len(c512_result) > 0:
                cf_data = c512_result
                method = "C512 custom chart"
                print(f"[{time.perf_counter()-t0:.1f}s] C512 returned {len(cf_data)} CF values")
            else:
                print(f"[{time.perf_counter()-t0:.1f}s] C512 unavailable -- switching to BinData v2")

        if not cf_data:
            method = "BinData v2 + manual CF"
            print(f"[{time.perf_counter()-t0:.1f}s] BinData v2 fallback (3 parallel TZ calls)...")

            non_pac = CDT_SITES | PUERTO_RICO_SITES
            pac_inv = [i for i in inverters if i["siteId"] not in non_pac]
            cdt_inv = [i for i in inverters if i["siteId"] in CDT_SITES]
            pri_inv = [i for i in inverters if i["siteId"] in PUERTO_RICO_SITES]

            tasks = []
            if pac_inv:
                tasks.append(query_bindata(session, token, pac_inv, date_str, "America/Los_Angeles"))
            if cdt_inv:
                tasks.append(query_bindata(session, token, cdt_inv, date_str, "America/Chicago"))
            if pri_inv:
                tasks.append(query_bindata(session, token, pri_inv, date_str, "America/Puerto_Rico"))

            results = await asyncio.gather(*tasks)

            for batch_result in results:
                for hw_id, vals in batch_result.items():
                    cf_data[hw_id] = vals["cf"]

            print(f"[{time.perf_counter()-t0:.1f}s] BinData returned {len(cf_data)} values")

    elapsed = time.perf_counter() - t0
    return inverters, cf_data, method, elapsed

# ---------------------------------------------------------------------------
# BinData v2 — hourly (BinHour)
# ---------------------------------------------------------------------------

async def query_bindata_hourly(
    session: aiohttp.ClientSession,
    token: str,
    inverters: list[dict],
    target_date: str,
    tz: str,
) -> dict[int, list]:
    """
    POST /v2/Data/BinData with Bin1Hour.

    Returns {hardwareId: [cf_pct_or_none, ...]} — exactly 24 entries (h=0..23).
    Nighttime hours not returned by the API are filled with None.

    CF% per hour = (kWh_in_hour / rated_kw) * 100.
    """
    next_date = (date.fromisoformat(target_date) + timedelta(days=1)).isoformat()
    url = f"{BASE_URL}/v2/Data/BinData"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    fields = []
    for inv in inverters:
        if inv["energyField"]:
            fields.append({
                "hardwareId": inv["hardwareId"],
                "siteId": inv["siteId"],
                "fieldName": inv["energyField"],
                "function": "Diff",
            })

    if not fields:
        return {}

    # Same format as query_bindata_daily: dates/binSize as URL params, fields list as JSON body
    params = {
        "from": f"{target_date}T00:00:00",
        "to": f"{next_date}T00:00:00",
        "binSizes": "Bin1Hour",
        "tz": tz,
    }

    async with session.post(url, params=params, json=fields, headers=headers) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"BinData hourly [{tz}] HTTP {resp.status}: {body[:300]}")
        data = await resp.json(content_type=None)

    info  = data.get("info", [])
    items = data.get("items", [])
    hw_to_idx = {entry["hardwareId"]: entry["dataIndex"] for entry in info}

    inv_lookup = {inv["hardwareId"]: inv for inv in inverters}

    # Build timestamp -> row mapping (nighttime hours absent from API response)
    # Timestamp key = first 13 chars e.g. "2026-05-19T06"
    ts_to_row: dict[str, list] = {}
    for item in items:
        ts = (item.get("timestamp") or "")[:13]
        if ts:
            ts_to_row[ts] = item.get("data", [])

    results: dict[int, list] = {}
    for hw_id, idx in hw_to_idx.items():
        inv = inv_lookup.get(hw_id, {})
        rated_kw = inv.get("ratedKw") or 0
        hourly: list = []
        for h in range(24):
            ts_key = f"{target_date}T{h:02d}"
            row = ts_to_row.get(ts_key)
            if row is None:
                hourly.append(None)
                continue
            raw = row[idx] if idx < len(row) else None
            if raw is None:
                hourly.append(None)
            else:
                try:
                    kwh = float(raw)
                except (TypeError, ValueError):
                    hourly.append(None)
                    continue
                # 'NaN' string from API (data gap / inverter offline) → skip
                if math.isnan(kwh):
                    hourly.append(None)
                    continue
                cf = (kwh / rated_kw * 100) if rated_kw > 0 else None
                if cf is not None:
                    # Clamp negative values (metering noise at night)
                    if cf < 0.0:
                        cf = 0.0
                    # Cap at 150%: values >150% are data-gap catch-ups (multi-hour Diff
                    # compressed into one bin when communication resumes after an outage)
                    elif cf > 150.0:
                        cf = None
                hourly.append(cf)
        results[hw_id] = hourly

    return results

async def fetch_hourly_cf(
    date_str: str,
    username: str,
    password: str,
    token: Optional[str] = None,
    debug: bool = False,
    rated_fallback=None,
) -> tuple[list[dict], dict[int, list], float]:
    """
    Auth → hardware discovery → 3-timezone BinHour calls.

    ``rated_fallback(inverter_dict) -> kW | None`` supplies a nameplate (the
    registry's) for an inverter whose API config carried none; without a divisor
    its CF is None every day and a persistently dark unit never becomes a ticket.

    ``inverters.failed_sites`` (site id -> reason) lists sites whose hardware or
    BinData could not be read, so the caller can report a PARTIAL day.

    Returns:
        (inverters, hourly_cf, elapsed_seconds)
        - inverters: list of inverter dicts
        - hourly_cf: {hardwareId: [cf_pct_or_none, ...]} one entry per hourly bin
        - elapsed: seconds elapsed
    """
    t0 = time.perf_counter()

    async with new_session() as session:

        token = await _ensure_valid_token(session, username, password, token)
        print(f"[{time.perf_counter()-t0:.1f}s] Auth OK")

        # The CF feed names its sites from SITE_NAMES too; it must not depend on
        # the alerts path having refreshed them earlier in the same process.
        await maybe_refresh_site_names(session, username, password)

        print(f"[{time.perf_counter()-t0:.1f}s] Hardware discovery ({len(SITE_IDS)} sites)...")
        inverters = await discover_inverters(session, token, debug=debug)
        if not isinstance(inverters, InverterList):
            inverters = InverterList(inverters)
        print(f"[{time.perf_counter()-t0:.1f}s] Found {len(inverters)} inverters")

        if rated_fallback is not None:
            for inv in inverters:
                if not inv.get("ratedKw"):
                    try:
                        kw = rated_fallback(inv)
                    except Exception:
                        kw = None
                    if kw and kw > 0:
                        inv["ratedKw"] = float(kw)
                        inv["ratedKwSource"] = "registry"

        if debug:
            no_kw = [i for i in inverters if not i.get("ratedKw")]
            no_field = [i for i in inverters if not i.get("energyField")]
            print(f"  rated_kw missing: {len(no_kw)}/{len(inverters)} inverters")
            print(f"  energyField missing: {len(no_field)}/{len(inverters)} inverters")
            for inv in inverters[:3]:
                print(f"  sample: {inv}")

        print(f"[{time.perf_counter()-t0:.1f}s] Bin1Hour fetch (3 TZ batches)...")
        non_pac = CDT_SITES | PUERTO_RICO_SITES
        pac_inv = [i for i in inverters if i["siteId"] not in non_pac]
        cdt_inv = [i for i in inverters if i["siteId"] in CDT_SITES]
        pri_inv = [i for i in inverters if i["siteId"] in PUERTO_RICO_SITES]

        batches = []          # (inverters in the batch, coroutine)
        if pac_inv:
            batches.append((pac_inv, query_bindata_hourly(session, token, pac_inv, date_str, "America/Los_Angeles")))
        if cdt_inv:
            batches.append((cdt_inv, query_bindata_hourly(session, token, cdt_inv, date_str, "America/Chicago")))
        if pri_inv:
            batches.append((pri_inv, query_bindata_hourly(session, token, pri_inv, date_str, "America/Puerto_Rico")))

        # One timezone batch failing must not discard the others (it used to
        # abort the gather and lose the whole day), nor pass as complete.
        batch_results = await asyncio.gather(*(c for _, c in batches), return_exceptions=True)

        hourly_cf: dict[int, list] = {}
        batch_errors = []
        for (batch_invs, _c), batch in zip(batches, batch_results):
            if isinstance(batch, Exception):
                batch_errors.append(batch)
                for inv in batch_invs:
                    inverters.failed_sites[inv["siteId"]] = (
                        f"BinData {type(batch).__name__}: {batch}")
                continue
            hourly_cf.update(batch)
        if batches and len(batch_errors) == len(batches):
            from core.providers.monitoring.errors import ProviderUnavailable
            raise ProviderUnavailable(f"AlsoEnergy BinData failed for every batch: {batch_errors[0]}")

        print(f"[{time.perf_counter()-t0:.1f}s] Hourly CF fetched for {len(hourly_cf)} inverters")

    elapsed = time.perf_counter() - t0
    return inverters, hourly_cf, elapsed

# ---------------------------------------------------------------------------
# Alerts — GET /Sites/{siteId}/Alerts
# ---------------------------------------------------------------------------

async def _fetch_site_alerts_raw(
    session: aiohttp.ClientSession,
    token: str,
    site_id: int,
) -> tuple[int, list]:
    """GET /Sites/{site_id}/Alerts -> (site_id, raw_alerts_list)."""
    url = f"{BASE_URL}/Sites/{site_id}/Alerts"
    headers = {"Authorization": f"Bearer {token}"}
    async with session.get(url, headers=headers) as resp:
        if resp.status == 204:
            return site_id, []   # No alerts — normal for healthy sites
        if resp.status != 200:
            # A non-200 is "could not ask", never "no alerts": returning [] here
            # made reconcile stamp ae_normal_at on every open ticket at the site.
            body = await resp.text()
            _raise_for_status(f"site {site_id} alerts", resp.status, body)
        data = await resp.json(content_type=None)
    alerts = data if isinstance(data, list) else data.get("alerts", data.get("items", []))
    return site_id, alerts if isinstance(alerts, list) else []

def normalize_raw_alert(site_id: int, alert: dict, now_utc: datetime) -> list[dict]:
    """Expand one raw /Sites/{id}/Alerts entry into normalized rows (one per
    device). THE one definition — fetch_open_alerts and the AlsoEnergyDriver
    both consume it. Row shape:
        site_id, site_name, alert_id, alert_code, alert_description,
        device_id, device_description, fired_at (ISO str), duration_hrs,
        acknowledged (bool), alert_impact (int)
    """
    rows: list[dict] = []
    # API returns timestamp as "timestamp" (ISO 8601 with TZ offset)
    fired_raw = (
        alert.get("timestamp")
        or alert.get("firedTimestamp")
        or alert.get("alertTimestamp")
        or alert.get("startTime")
        or ""
    )
    try:
        fired_dt = datetime.fromisoformat(fired_raw.replace("Z", "+00:00"))
        fired_at = fired_dt.isoformat()
        duration_hrs = round((now_utc - fired_dt).total_seconds() / 3600, 1)
    except Exception:
        fired_at = fired_raw
        duration_hrs = None

    # Device info lives in alert["parent"] (single device per alert)
    # Older or future endpoints may use devices[] or hardware[]; keep fallbacks.
    parent = alert.get("parent") or {}
    devices = alert.get("devices") or alert.get("hardware") or []
    if not devices:
        hw_id = (
            parent.get("id")
            or alert.get("hardwareId")
            or alert.get("deviceId")
            or ""
        )
        hw_name = (
            parent.get("name")
            or alert.get("hardwareName")
            or alert.get("deviceName")
            or alert.get("deviceDescription")
            or "—"
        )
        devices = [{"hardwareId": hw_id, "hardwareName": hw_name}]

    for device in devices:
        device_id = device.get("hardwareId") or device.get("id") or device.get("deviceId") or ""
        device_desc = (
            device.get("hardwareName")
            or device.get("name")
            or device.get("deviceName")
            or device.get("deviceDescription")
            or "—"
        )
        # Prefer "title" (includes code + type) then "message" then "description"
        alert_desc = (
            alert.get("title")
            or alert.get("message")
            or alert.get("alertCodeDescription")
            or alert.get("description")
            or alert.get("alertDescription")
            or alert.get("faultDescription")
            or "—"
        )
        rows.append({
            "site_id":           site_id,
            "site_name":         SITE_NAMES.get(site_id, str(site_id)),
            "alert_id":          str(alert.get("id") or alert.get("alertId") or ""),
            "alert_code":        alert.get("alertCode") or alert.get("code") or "",
            "alert_description": alert_desc,
            "device_id":         str(device_id) if device_id else "",
            "device_description": device_desc,
            "fired_at":          fired_at,
            "duration_hrs":      duration_hrs,
            "acknowledged":      alert.get("isAcknowledged", alert.get("acknowledged", False)),
            "alert_impact":      alert.get("alertImpact") or alert.get("impact") or 0,
        })
    return rows


class OpenAlerts(list):
    """The alert rows plus WHICH sites were actually asked (design decision D2).

    A plain list cannot tell "site answered, nothing open" from "site could not
    be asked". ``ok_sites`` answered (possibly with nothing); ``failed_sites``
    maps site id -> reason. A caller reconciling "alert absent => cleared" must
    restrict itself to ``ok_sites``. It is a ``list`` subclass so every existing
    ``alerts, elapsed = await fetch_open_alerts(...)`` consumer is unchanged.
    """

    def __init__(self, items=(), ok_sites=(), failed_sites=None):
        super().__init__(items)
        self.ok_sites = set(ok_sites)
        self.failed_sites = dict(failed_sites or {})


async def fetch_open_alerts(
    username: str,
    password: str,
    token: Optional[str] = None,
    debug: bool = False,
) -> tuple[list[dict], float]:
    """
    Fetch all open alerts across all 27 sites in parallel.

    Returns:
        (alerts, elapsed_seconds)

    Each alert dict contains:
        site_id, site_name, alert_id, alert_code, alert_description,
        device_id, device_description, fired_at (ISO str), duration_hrs,
        acknowledged (bool), alert_impact (int)

    Multi-device alerts are expanded: one row per device.
    Results sorted by alert_impact desc, then duration_hrs desc.

    ``alerts`` is an :class:`OpenAlerts`: ``.ok_sites`` / ``.failed_sites`` say
    which sites answered. When EVERY site failed, raises ProviderUnavailable —
    monitoring is blind, which is not an empty answer.
    """
    t0 = time.perf_counter()
    async with new_session() as session:
        token = await _ensure_valid_token(session, username, password, token)
        print(f"[{time.perf_counter()-t0:.1f}s] Auth OK")

        # Keep site names current — AlsoEnergy renames sites, and a stale name
        # silently lands in incident_tracker.
        await maybe_refresh_site_names(session, username, password)

        print(f"[{time.perf_counter()-t0:.1f}s] Fetching alerts ({len(SITE_IDS)} sites)...")
        tasks = [_fetch_site_alerts_raw(session, token, sid) for sid in list(SITE_IDS)]
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)

    now_utc = datetime.now(timezone.utc)
    all_alerts: list[dict] = []
    ok_sites: set = set()
    failed_sites: dict = {}

    for site_id, result in zip(list(SITE_IDS), raw_results):
        if isinstance(result, Exception):
            print(f"  WARNING: site {site_id} alerts raised: {result}")
            failed_sites[site_id] = f"{type(result).__name__}: {result}"
            continue
        _, raw_alerts = result
        ok_sites.add(site_id)

        for alert in raw_alerts:
            all_alerts.extend(normalize_raw_alert(site_id, alert, now_utc))

    if failed_sites and not ok_sites:
        from core.providers.monitoring.errors import ProviderUnavailable
        first = next(iter(failed_sites.values()))
        raise ProviderUnavailable(
            f"AlsoEnergy alerts: all {len(failed_sites)} sites failed ({first})")

    # Sort: highest impact first, then longest duration
    all_alerts.sort(key=lambda a: (-(a["alert_impact"] or 0), -(a["duration_hrs"] or 0)))

    sites_with = len(set(a["site_id"] for a in all_alerts))
    elapsed = time.perf_counter() - t0
    print(f"[{elapsed:.1f}s] {len(all_alerts)} alert(s) across {sites_with}/{len(SITE_IDS)} sites")

    if debug and all_alerts:
        print("\n--- Sample alert ---")
        print(json.dumps(all_alerts[0], indent=2, default=str))

    return OpenAlerts(all_alerts, ok_sites, failed_sites), elapsed
