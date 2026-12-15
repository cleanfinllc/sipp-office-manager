"""SMA sandbox validation — runs when SMA_CLIENT_ID/SECRET exist.

The SMADriver is a spec-grounded STUB: zero capabilities declared, not
registered with the factory. This suite is the ratchet that flips both —
once sandbox data flows, the tests below FAIL until:

  1. the demonstrated capabilities are declared on SMADriver, and
  2. ``register_provider("sma", SMADriver)`` is added (plus the __init__
     import), and
  3. the not-registered pin in tests/unit/test_energy_capabilities.py is
     updated.

Until credentials exist it skips with a named reason (tests/capabilities.py
— never an opt-in flag). Everything here is read-only against the SANDBOX.
"""
from __future__ import annotations

import pytest

from tests.capabilities import sma_reason

_reason = sma_reason()
pytestmark = pytest.mark.skipif(bool(_reason), reason=_reason)


@pytest.fixture(scope="module")
def driver():
    from core.providers.monitoring.sma import SMADriver
    drv = SMADriver.from_env()
    assert drv._environment != "production", (
        "run this suite against the sandbox first; production needs "
        "per-plant owner consent (scripts/sma_consent.py)")
    return drv


def test_token_endpoint_shape(driver):
    """First live pin: the client-credentials grant against
    auth.smaapis.de actually mints a bearer. If this fails, fix
    SMADriver._token to the real endpoint/payload before anything else."""
    tok = driver._token()
    assert tok and len(tok) > 20


def test_plants_list(driver):
    sites = driver.list_sites()
    assert sites, "sandbox returned no plants"
    assert all(s["site_id"] for s in sites)


def test_devices_and_measurements_then_ratchet(driver):
    """Fetch devices + one EnergyBalance day for the first plant, RAW —
    then require the capability declarations to catch up."""
    sites = driver.list_sites()
    plant_id = sites[0]["site_id"]

    devices_raw = driver._get(f"/v1/plants/{plant_id}/devices")
    devices = driver.normalize_devices(devices_raw)
    assert devices, "sandbox plant has no active devices"

    meas_raw = driver._get(
        f"/v1/plants/{plant_id}/measurements/sets/EnergyBalance/Day")
    series = driver.normalize_energy_series(meas_raw)
    assert series, "no EnergyBalance measurements returned"
    assert any(r["pv_generation"] is not None for r in series), (
        "every pvGeneration bin is None — check setType/period against "
        "this sandbox plant before declaring anything")

    # ── THE RATCHET ──
    from core.providers.monitoring.capabilities import Capability
    from core.providers.monitoring.factory import list_registered_providers
    assert Capability.SITE_DISCOVERY in driver.capabilities, (
        "live sandbox discovery works — declare SITE_DISCOVERY (and the "
        "other demonstrated capabilities) on SMADriver, implement the "
        "gated methods over the normalizers, and register the driver")
    assert "sma" in list_registered_providers(), (
        "SMA works live — register_provider('sma', SMADriver) and update "
        "the not-registered pin in test_energy_capabilities.py")
