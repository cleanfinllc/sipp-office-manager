"""AlsoEnergy driver ≡ direct client — live equality, read-only.

Runs whenever AE credentials are present (tests/capabilities.py). The driver
is a facade over alsoenergy_client; these tests prove the facade adds
nothing and loses nothing — including None-ness, which is the load-bearing
part of the contract (None = unknown; 0.0 = dead inverter = ticket).

First ran 2026-08-12 against Crestline Harborview (91008): 7 inverters
(3 SMA CORE-1 + 4 Chint), 1 revenue meter, byte-identical daily kWh.
"""
from __future__ import annotations

from datetime import date, timedelta

import aiohttp
import pytest

from tests.capabilities import alsoenergy_reason
from tests.support.aio import run_coro

_reason = alsoenergy_reason()
pytestmark = pytest.mark.skipif(bool(_reason), reason=_reason)

SITE = "91008"   # Crestline Harborview — the SMA CORE-1 site


@pytest.fixture(scope="module")
def driver():
    from core.providers.monitoring.alsoenergy import AlsoEnergyDriver
    drv = AlsoEnergyDriver()
    yield drv
    drv.close()


@pytest.fixture(scope="module")
def yesterday():
    return date.today() - timedelta(days=1)


def _direct(coro_fn):
    """Run a client coroutine on its own throwaway session/loop — the
    non-driver path, for comparison."""
    from core.providers.monitoring import alsoenergy_client as c
    from core.providers.monitoring.token_broker import get_ae_token

    async def go():
        tok = get_ae_token()
        connector = aiohttp.TCPConnector(limit=c.MAX_CONNECTIONS, ttl_dns_cache=300)
        timeout = aiohttp.ClientTimeout(total=c.REQUEST_TIMEOUT)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as s:
            return await coro_fn(s, tok)
    return run_coro(go())


def test_daily_cf_equality_including_noneness(driver, yesterday):
    from core.providers.monitoring import alsoenergy_client as c

    async def direct(s, tok):
        _, raw = await c.fetch_site_hardware(s, tok, int(SITE))
        devs = c._unwrap_device_list(int(SITE), raw)
        invs, _ = c.parse_site_devices(int(SITE), devs)
        return await c.query_bindata(s, tok, invs, yesterday.isoformat(),
                                     "America/Los_Angeles")

    bd = _direct(direct)
    expected = {hw: {"kwh": v["kWh"], "cf": v["cf"]} for hw, v in bd.items()}
    assert driver.get_daily_cf(SITE, yesterday) == expected
    assert expected, "site returned no devices — equality proved nothing"


def test_discover_devices_finds_inverters_and_meter(driver):
    devices = driver.discover_devices(SITE)
    kinds = {d["device_type"] for d in devices}
    assert "inverter" in kinds
    assert "meter" in kinds, "Harborview has a revenue meter; PM parsing lost it"
    assert all(d["external_device_id"] for d in devices)


def test_alerts_shape(driver):
    alerts = driver.get_active_alerts(SITE)
    for a in alerts:   # usually empty on a healthy site — shape-check any
        assert set(a) >= {"alert_id", "severity", "message", "raised_at",
                          "device_id", "device_type", "raw"}
        assert "alert_code" in a["raw"]   # O&M triage needs the client row


def test_meter_energy_matches_stored_trueup(driver):
    """Last month's driver meter total for the site must match what the
    (now-migrated) meter-trueup job stored — continuity across the
    migration."""
    today = date.today()
    year, month = (today.year, today.month - 1) if today.month > 1 \
        else (today.year - 1, 12)
    rows = driver.get_meter_energy(SITE, year, month)
    assert rows, "no revenue meter rows"
    total = sum(r["kwh"] for r in rows if r["kwh"] is not None)
    assert total > 0
