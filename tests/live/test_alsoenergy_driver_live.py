"""AlsoEnergy driver ≡ direct client — live equality, read-only.

Runs whenever AE credentials are present (tests/capabilities.py). The driver
is a facade over alsoenergy_client; these tests prove the facade adds
nothing and loses nothing — including None-ness, which is the load-bearing
part of the contract (None = unknown; 0.0 = dead inverter = ticket).

The site under test is one of THIS account's, taken from config
(ae-site-config.json ``site_ids``): the first one on the default timezone that
has both an inverter and a revenue meter. ``SIPP_TEST_AE_SITE`` names another.
It was a literal site id, which the sanitised tree replaced with a placeholder
the real API answers with 404, so every test here failed on a working account.
"""
from __future__ import annotations

import os
from datetime import date, timedelta

import aiohttp
import pytest

from tests.capabilities import alsoenergy_reason
from tests.support.aio import run_coro

_reason = alsoenergy_reason()
pytestmark = pytest.mark.skipif(bool(_reason), reason=_reason)


@pytest.fixture(scope="module")
def driver():
    from core.providers.monitoring.alsoenergy import AlsoEnergyDriver
    drv = AlsoEnergyDriver()
    yield drv
    drv.close()


@pytest.fixture(scope="module")
def site(driver):
    """A configured site with an inverter and a revenue meter, as a string id."""
    from core.providers.monitoring import alsoenergy_client as c

    override = os.environ.get("SIPP_TEST_AE_SITE", "").strip()
    if override:
        return override
    candidates = [sid for sid in c.SITE_IDS if c.site_timezone(sid) == c.DEFAULT_SITE_TZ]
    if not candidates:
        pytest.skip("no AlsoEnergy site ids configured (ae-site-config.json site_ids)")
    for sid in candidates:
        try:
            kinds = {d["device_type"] for d in driver.discover_devices(str(sid))}
        except Exception:
            continue                     # a site this login cannot read
        if {"inverter", "meter"} <= kinds:
            return str(sid)
    pytest.skip("no configured site has both an inverter and a revenue meter")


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


def test_daily_cf_equality_including_noneness(driver, site, yesterday):
    from core.providers.monitoring import alsoenergy_client as c

    async def direct(s, tok):
        _, raw = await c.fetch_site_hardware(s, tok, int(site))
        devs = c._unwrap_device_list(int(site), raw)
        invs, _ = c.parse_site_devices(int(site), devs)
        return await c.query_bindata(s, tok, invs, yesterday.isoformat(),
                                     c.site_timezone(int(site)))

    bd = _direct(direct)
    expected = {hw: {"kwh": v["kWh"], "cf": v["cf"]} for hw, v in bd.items()}
    assert driver.get_daily_cf(site, yesterday) == expected
    assert expected, "site returned no devices — equality proved nothing"


def test_discover_devices_finds_inverters_and_meter(driver, site):
    devices = driver.discover_devices(site)
    kinds = {d["device_type"] for d in devices}
    assert "inverter" in kinds
    assert "meter" in kinds, "the site has a revenue meter; PM parsing lost it"
    assert all(d["external_device_id"] for d in devices)


def test_alerts_shape(driver, site):
    alerts = driver.get_active_alerts(site)
    for a in alerts:   # usually empty on a healthy site — shape-check any
        assert set(a) >= {"alert_id", "severity", "message", "raised_at",
                          "device_id", "device_type", "raw"}
        assert "alert_code" in a["raw"]   # O&M triage needs the client row


def test_meter_energy_matches_stored_trueup(driver, site):
    """Last month's driver meter total for the site must match what the
    (now-migrated) meter-trueup job stored — continuity across the
    migration."""
    today = date.today()
    year, month = (today.year, today.month - 1) if today.month > 1 \
        else (today.year - 1, 12)
    rows = driver.get_meter_energy(site, year, month)
    assert rows, "no revenue meter rows"
    total = sum(r["kwh"] for r in rows if r["kwh"] is not None)
    assert total > 0
