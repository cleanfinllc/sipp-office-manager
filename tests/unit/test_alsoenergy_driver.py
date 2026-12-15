"""AlsoEnergy driver + client-move guards.

Device/alert fixture shapes are transcribed from real /Sites/{id}/Hardware
and /Sites/{id}/Alerts responses observed live 2026-08-12 (Harborview site
91008) — never from what the parser wants (the Graph/Gmail lesson).
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


# ── The move: shim must ALIAS, not copy ─────────────────────────────────────

def test_ae_lib_shim_is_module_alias():
    """modules/om-manager/lib/ae_lib.py must alias the core client module —
    a star-import copy loses underscore names
    (_ensure_valid_token) and serves stale SITE_NAMES after a rebind."""
    sys.path.insert(0, str(REPO_ROOT / "modules" / "om-manager"))
    try:
        import lib.ae_lib as shim
        from core.providers.monitoring import alsoenergy_client as client
        assert shim is client, "shim must sys.modules-alias the client module"
        assert hasattr(shim, "_ensure_valid_token")
    finally:
        sys.path.remove(str(REPO_ROOT / "modules" / "om-manager"))


def test_parse_swallows_only_missing_aiohttp():
    """1-parse-alsoEnergy.py may degrade to the email path ONLY when aiohttp
    is genuinely absent; any other import failure (stale image missing the
    core module) must raise. Pinned on the source since the script guards at
    import time."""
    src = (REPO_ROOT / "modules" / "om-manager" / "scripts"
           / "1-parse-alsoEnergy.py").read_text()
    assert 'if "aiohttp" not in str(_ae_exc)' in src
    assert "raise RuntimeError" in src


# ── parse_site_devices: the one device-parsing definition ───────────────────

def _pv_device(name, hw_id, string_id="", fields=("KwhAC", "KWHnet")):
    # Shape observed live: functionCode PV, fieldsArchived carries the
    # case-sensitive energy field names, config.inverterConfig has ratedAcPower.
    return {
        "functionCode": "PV", "hardwareId": hw_id, "name": name,
        "deviceType": "Inverter", "stringId": string_id,
        "fieldsArchived": list(fields),
        "config": {"inverterConfig": [{"ratedAcPower": 62.5}]},
    }


def _pm_device(name, hw_id, fields=("KWHnet", "KWHdel")):
    return {
        "functionCode": "PM", "hardwareId": hw_id, "name": name,
        "deviceType": "Meter", "fieldsArchived": list(fields),
    }


def test_parse_site_devices_splits_pv_and_pm():
    from core.providers.monitoring.alsoenergy_client import parse_site_devices
    invs, meters = parse_site_devices(91008, [
        _pv_device("SMA CORE-1 62kW - Inv 1", 300912),
        _pm_device("Revenue Meter", 340000),
        {"functionCode": "WS", "hardwareId": 1, "name": "Weather"},  # ignored
    ])
    assert [i["hardwareId"] for i in invs] == [300912]
    assert invs[0]["ratedKw"] == 62.5
    assert [m["hardwareId"] for m in meters] == [340000]
    assert meters[0]["energyField"] == "KWHnet"   # net preferred over del


def test_net_energy_site_prefers_kwhnet(monkeypatch):
    """A site listed in ae-site-config ``net_energy_sites`` archives KWHnet,
    not KwhAC. The list is pinned here, never read from the tenant's config:
    which sites are on it is that tenant's business."""
    from core.providers.monitoring import alsoenergy_client as client
    monkeypatch.setattr(client, "NET_ENERGY_SITES", {91006})
    invs, _ = client.parse_site_devices(91006, [
        _pv_device("Inv 1", 1, fields=("KWHnet", "KwhAC"))])
    assert invs[0]["energyField"] == "KWHnet"
    invs, _ = client.parse_site_devices(99999, [
        _pv_device("Inv 1", 1, fields=("KWHnet", "KwhAC"))])
    assert invs[0]["energyField"] == "KwhAC"


def test_inverters_are_batched_by_their_sites_timezone(monkeypatch):
    """One BinData batch per zone in use: a site absent from site_timezones is
    on the default zone, and ANY configured zone gets its own batch (two zones
    used to be named in code, so a third was queried as the default)."""
    from core.providers.monitoring import alsoenergy_client as client
    monkeypatch.setattr(client, "_SITE_TZ", {91006: "America/Denver",
                                             91007: "America/New_York"})
    groups = client.inverters_by_timezone([
        {"hardwareId": 1, "siteId": 100}, {"hardwareId": 2, "siteId": 91006},
        {"hardwareId": 3, "siteId": 91007}, {"hardwareId": 4, "siteId": 91006}])
    assert {tz: [i["hardwareId"] for i in invs] for tz, invs in groups.items()} == {
        client.DEFAULT_SITE_TZ: [1], "America/Denver": [2, 4], "America/New_York": [3]}
    assert client.site_timezone(91007) == "America/New_York"
    assert client.inverters_by_timezone([]) == {}


def test_string_id_reassigns_site():
    from core.providers.monitoring.alsoenergy_client import parse_site_devices
    invs, _ = parse_site_devices(91001, [
        _pv_device("Inv 1", 7, string_id="X_S91004_1")])
    assert invs[0]["siteId"] == 91004


def test_discover_inverters_uses_the_shared_parser():
    """discover_inverters must delegate to parse_site_devices — a second
    inline copy of the parsing is the rule-written-twice failure."""
    import inspect
    from core.providers.monitoring import alsoenergy_client as c
    src = inspect.getsource(c.discover_inverters)
    assert "parse_site_devices" in src


# ── normalize_raw_alert: the one alert-normalization definition ─────────────

def test_normalize_raw_alert_expands_devices():
    from core.providers.monitoring.alsoenergy_client import normalize_raw_alert
    now = datetime(2026, 8, 12, 12, 0, tzinfo=timezone.utc)
    rows = normalize_raw_alert(91008, {
        "id": 555, "title": "Detected: No Data", "alertCode": 418,
        "timestamp": "2026-08-11T12:00:00+00:00",
        "devices": [{"hardwareId": 1, "hardwareName": "Inv 1"},
                    {"hardwareId": 2, "hardwareName": "Inv 2"}],
        "alertImpact": 3,
    }, now)
    assert len(rows) == 2
    assert rows[0]["alert_id"] == "555"
    assert rows[0]["duration_hrs"] == 24.0
    assert {r["device_id"] for r in rows} == {"1", "2"}


def test_fetch_open_alerts_uses_the_shared_normalizer():
    import inspect
    from core.providers.monitoring import alsoenergy_client as c
    src = inspect.getsource(c.fetch_open_alerts)
    assert "normalize_raw_alert" in src


# ── Driver mapping ──────────────────────────────────────────────────────────

def test_driver_registered_with_capabilities():
    import core.providers.monitoring  # noqa: F401  (registers)
    from core.providers.monitoring.capabilities import Capability
    from core.providers.monitoring.factory import _PROVIDERS
    drv = _PROVIDERS["alsoenergy"]
    assert Capability.INVERTER_DAILY_CF in drv.capabilities
    assert Capability.ALERTS in drv.capabilities
    # Declared with the PR7 consumer migrations, each on a live-verified
    # basis: REVENUE_METER (July-2026 portfolio total matched the old path
    # to the cent: 1,605,769.80), EXPECTED_ENERGY (Chart/6 payload shapes
    # measured live 2026-08-12).
    assert Capability.REVENUE_METER in drv.capabilities
    assert Capability.EXPECTED_ENERGY in drv.capabilities
    # AE serves energy/CF, not electricals — never claimed:
    assert Capability.INVERTER_TELEMETRY not in drv.capabilities


def test_daily_cf_key_mapping_preserves_none(monkeypatch):
    """Client spells the energy key kWh; ABC contract says kwh. The rename
    must carry None through untouched."""
    from core.providers.monitoring.alsoenergy import AlsoEnergyDriver
    drv = AlsoEnergyDriver()
    monkeypatch.setattr(drv, "_site_inverters",
                        lambda s: [{"hardwareId": 1, "siteId": 91008,
                                    "energyField": "KwhAC", "ratedKw": 62.5}])
    monkeypatch.setattr(drv, "_session", lambda: None)
    monkeypatch.setattr(drv, "_token", lambda: "t")

    async def fake_bindata(session, token, inverters, target_date, tz):
        return {1: {"kWh": 452.0, "cf": 30.1}, 2: {"kWh": None, "cf": None}}
    monkeypatch.setattr(
        "core.providers.monitoring.alsoenergy_client.query_bindata",
        fake_bindata)

    from datetime import date
    out = drv.get_daily_cf("91008", date(2026, 8, 11))
    assert out == {1: {"kwh": 452.0, "cf": 30.1},
                   2: {"kwh": None, "cf": None}}
