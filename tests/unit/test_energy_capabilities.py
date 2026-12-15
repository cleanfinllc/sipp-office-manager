"""Capability model + factory guards for the monitoring provider layer.

Derived-list guards, the ``test_mail_provider_selection`` pattern: the set of
adapters is DISCOVERED from the package registry, never hand-written, so a
newly added driver is covered the moment it registers. The hand-written
five-file mail consumer list went stale the moment W9.4 added ten more —
don't repeat that here.
"""
from __future__ import annotations

import inspect
import json

import pytest

# Importing the package registers every adapter — solaredge was fully written
# and unreachable for months because __init__ omitted it.
import core.providers.monitoring  # noqa: F401
from core.providers.monitoring.base import MonitoringProvider
from core.providers.monitoring.capabilities import Capability, CapabilityError
from core.providers.monitoring.factory import (
    _PROVIDERS,
    get_monitoring_provider,
    list_registered_providers,
)


def _registered() -> dict:
    assert _PROVIDERS, "no adapters registered — package import broken"
    return dict(_PROVIDERS)


# ── Registration ────────────────────────────────────────────────────────────

def test_solaredge_is_registered():
    """The defect this layer shipped with: a finished adapter nobody could
    reach because __init__.py did not import it."""
    assert "solaredge" in list_registered_providers()


def test_all_known_adapters_registered():
    for name in ("enphase", "tesla", "solaredge"):
        assert name in list_registered_providers(), name


# ── Capability declarations (derived over the registry) ─────────────────────

@pytest.mark.parametrize("name", sorted(_registered()))
def test_every_driver_declares_capabilities(name):
    cls = _PROVIDERS[name]
    caps = cls.capabilities
    assert isinstance(caps, frozenset), f"{name}.capabilities must be a frozenset"
    assert caps, f"{name} declares no capabilities — declare what it serves"
    assert all(isinstance(c, Capability) for c in caps)


@pytest.mark.parametrize("name", sorted(_registered()))
def test_undeclared_capability_raises_named_error(name):
    """A driver asked for something it does not declare must refuse loudly,
    naming the provider and the capability — never return data-shaped nulls."""
    provider = get_monitoring_provider(name)
    undeclared = [c for c in Capability if c not in provider.capabilities]
    if not undeclared:
        pytest.skip(f"{name} declares every capability")
    cap = undeclared[0]
    with pytest.raises(CapabilityError) as exc_info:
        provider._require(cap)
    msg = str(exc_info.value)
    assert name in msg
    assert cap.name in msg


def test_sma_stub_not_registered_while_undeclared():
    """SMADriver is a spec-grounded stub: zero capabilities, NOT registered.
    The two facts must flip TOGETHER when tests/live/test_sma_live.py passes
    against the sandbox — registered-but-declaring-nothing would make every
    resolver lookup a dead end, and declaring without live validation is the
    claim-without-demonstration this layer forbids. (Deliberate hold, unlike
    the forgotten unregistered SolarEdge adapter this layer fixed.)"""
    from core.providers.monitoring.sma import SMADriver
    registered = "sma" in list_registered_providers()
    declared = bool(SMADriver.capabilities)
    assert registered == declared, (
        "sma registration and capability declarations must flip together "
        "(the test_sma_live.py ratchet)")
    if not registered:
        assert SMADriver.capabilities == frozenset()


def test_sma_normalizers_match_spec_shapes():
    """Pure normalizers pinned to the SANDBOX SWAGGER example shapes
    (swagger/v1/swagger.json, API build 1.39) — the only ground truth
    available before credentials exist. Re-pin from live responses when the
    sandbox suite first runs."""
    from core.providers.monitoring.sma import SMADriver
    devices = SMADriver.normalize_devices({
        "plant": {"plantId": "25057", "name": "Test plant"},
        "devices": [
            {"deviceId": "9001", "name": "STP 62-US-41", "type": "Inverter",
             "serial": "3011111111", "vendor": "SMA", "product": "STP62",
             "generatorPower": 62500, "isActive": True},
            {"deviceId": "9002", "name": "Old unit", "type": "Inverter",
             "isActive": False},   # deactivated — excluded
        ],
    })
    assert [d["external_device_id"] for d in devices] == ["9001"]
    assert devices[0]["rated_kw"] == 62.5
    assert devices[0]["device_type"] == "inverter"

    series = SMADriver.normalize_energy_series({
        "plant": {"plantId": "25057"},
        "setType": "EnergyBalance",
        "resolution": "FiveMinutes",
        "set": [
            {"time": "2026-08-13T03:34:26", "pvGeneration": 3445.543,
             "gridFeedIn": 245.783, "batteryStateOfCharge": 64.65},
            {"time": "2026-08-13T03:39:26"},   # all-nullable bin
        ],
    })
    assert series[0]["pv_generation"] == 3445.543
    assert series[1]["pv_generation"] is None, \
        "absent measurement must stay None — never fabricated"


def test_capability_error_is_notimplementederror():
    """Existing handlers catch NotImplementedError (run_storage_monitor's
    get_bess_data probe); CapabilityError must remain catchable there."""
    assert issubclass(CapabilityError, NotImplementedError)


def test_solaredge_inverter_data_refuses_without_key_never_stubs():
    """The old get_inverter_data returned inventory rows with every electrical
    field None — a stub shaped like data. The real /equipment implementation
    must refuse BY NAME when it cannot serve (no key), and the capability
    stays undeclared until tests/live/test_solaredge_live.py's ratchet
    demonstrates real electricals (it then FAILS until the declaration is
    added — honest in both directions)."""
    from core.providers.monitoring.solaredge import SolarEdgeAdapter
    p = SolarEdgeAdapter(api_key="")
    p._api_key = ""            # ensure no ambient env key leaks in
    assert Capability.INVERTER_TELEMETRY not in p.capabilities
    from datetime import datetime
    with pytest.raises(CapabilityError, match="solaredge.*INVERTER_TELEMETRY"):
        p.get_inverter_data("1", datetime(2026, 1, 1), datetime(2026, 1, 2))


def test_base_extension_methods_default_to_capability_error():
    """The five additive ABC methods raise a NAMED CapabilityError by default
    so a driver that predates them cannot silently serve nothing."""
    p = get_monitoring_provider("tesla")
    from datetime import date
    d = date(2026, 1, 1)
    for call, cap in [
        (lambda: p.get_daily_cf("x", d), Capability.INVERTER_DAILY_CF),
        (lambda: p.get_hourly_cf("x", d), Capability.ENERGY_HOURLY),
        (lambda: p.get_expected_energy("x", d, d), Capability.EXPECTED_ENERGY),
        (lambda: p.get_meter_energy("x", 2026, 1), Capability.REVENUE_METER),
    ]:
        with pytest.raises(CapabilityError) as exc_info:
            call()
        assert cap.name in str(exc_info.value)


# ── Factory behavior ────────────────────────────────────────────────────────

def test_factory_requires_provider_name():
    with pytest.raises(ValueError, match="No monitoring provider specified"):
        get_monitoring_provider(None)


def test_factory_unknown_provider_raises():
    with pytest.raises(ValueError, match="Unknown monitoring provider"):
        get_monitoring_provider("nonexistent_oem")


def test_factory_does_not_read_monitoring_json():
    """monitoring.json is email-pattern config for the AE parser; the factory
    reading it was the name collision that made the no-arg path always raise.
    Enforced on the source so a config read cannot creep back in."""
    import core.providers.monitoring.factory as factory_mod
    src = inspect.getsource(factory_mod)
    assert "monitoring.json" not in src.replace(
        "``config/monitoring.json``", ""), (
        "factory.py must not read config/monitoring.json"
    )


@pytest.mark.parametrize("name", sorted(_registered()))
def test_factory_no_kwargs_uses_from_env(name):
    """Every registered adapter must expose from_env() so the factory's
    no-kwargs path (used by infra-check, tesla_setup, oem_adapter_ingest,
    run_storage_monitor) keeps working for every driver."""
    cls = _PROVIDERS[name]
    assert hasattr(cls, "from_env"), f"{name} needs from_env()"
    provider = get_monitoring_provider(name)
    assert isinstance(provider, MonitoringProvider)


def test_factory_kwargs_are_injected():
    p = get_monitoring_provider("solaredge", api_key="injected-key")
    assert p._api_key == "injected-key"


def test_bare_ctor_still_reads_env(monkeypatch):
    """Production (oem_adapter_ingest run_bess_ingestion) and the powerwall
    tests construct TeslaProvider() bare and expect env-reading; ctor
    injection must not have changed that."""
    monkeypatch.setenv("TESLA_ENERGY_SITE_ID", "env-site-42")
    from core.providers.monitoring.tesla import TeslaProvider
    p = TeslaProvider()
    assert p._site_id == "env-site-42"
    # And the kwarg wins over env when both are present.
    p2 = TeslaProvider(site_id="kwarg-site")
    assert p2._site_id == "kwarg-site"


def test_solaredge_site_keys_read_config(monkeypatch, tmp_path):
    """Live-suite key discovery reads config/local/energy-sources.json ->
    solaredge_api_keys — the config layer is the source of truth for the
    SolarEdge keys, not .env.local (the user's directive: keys in config)."""
    import core.config_loader as cl
    from tests.capabilities import solaredge_site_keys
    cfg = tmp_path / "energy-sources.json"
    cfg.write_text(json.dumps({
        "solaredge_api_keys": {"111": "k1", "222": "k2", "_note": "doc"},
    }))
    monkeypatch.setattr(cl, "config_path", lambda name: cfg)
    monkeypatch.delenv("SOLAREDGE_API_KEY_111", raising=False)
    monkeypatch.delenv("SOLAREDGE_API_KEY_222", raising=False)
    keys = solaredge_site_keys()
    assert keys.get("111") == "k1"
    assert keys.get("222") == "k2"
    assert "_note" not in keys
