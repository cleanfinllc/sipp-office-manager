"""Binding-scoped provider construction — per-site SolarEdge keys.

SolarEdge issues ONE API KEY PER SITE, so the adapter serving a binding must
be built with THAT binding's key: two sites with two keys get two adapters,
a missing key is a NAMED failure (never a silent empty-credential adapter),
and account-scoped providers keep their from_env()/broker paths.
"""
from __future__ import annotations

import json

import pytest

from core.providers.monitoring.resolver import (
    CredentialUnresolved,
    SiteBinding,
    _PROVIDER_CACHE,
    provider_for,
)


def _binding(provider="solaredge", ext="1234567", ref=None, name="Site A"):
    return SiteBinding(
        physical_site_id=1, site_name=name, project_co="LLC A",
        provider=provider, external_site_id=ext,
        credential_ref=ref if ref is not None else f"SOLAREDGE_API_KEY_{ext}",
        priority=1, role="primary", active=True, timezone=None)


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    _PROVIDER_CACHE.clear()
    # force the env secrets backend regardless of ambient PROJECT_ID
    monkeypatch.setenv("SECRETS_BACKEND", "env")
    yield
    _PROVIDER_CACHE.clear()


def test_two_sites_two_keys_two_adapters(monkeypatch):
    monkeypatch.setenv("SOLAREDGE_API_KEY_1234567", "key-one")
    monkeypatch.setenv("SOLAREDGE_API_KEY_7654321", "key-two")
    a = provider_for(_binding(ext="1234567"))
    b = provider_for(_binding(ext="7654321", name="Site B"))
    assert a is not b
    assert a._api_key == "key-one"
    assert b._api_key == "key-two"


def test_shared_key_shares_adapter(monkeypatch):
    monkeypatch.setenv("SOLAREDGE_API_KEY_1234567", "same-key")
    a = provider_for(_binding())
    b = provider_for(_binding())
    assert a is b


def test_missing_key_is_named_failure(monkeypatch):
    monkeypatch.delenv("SOLAREDGE_API_KEY_1234567", raising=False)
    monkeypatch.delenv("SOLAREDGE_API_KEY", raising=False)
    with pytest.raises(CredentialUnresolved) as exc_info:
        provider_for(_binding())
    msg = str(exc_info.value)
    assert "SOLAREDGE_API_KEY_1234567" in msg
    assert "Site A" in msg


def test_conventional_name_fallback(monkeypatch):
    """A binding synced before the ref convention (or with a legacy
    'solaredge/main' ref) still finds SOLAREDGE_API_KEY_<ext>."""
    monkeypatch.setenv("SOLAREDGE_API_KEY_1234567", "conv-key")
    p = provider_for(_binding(ref="solaredge/main"))
    assert p._api_key == "conv-key"


def test_legacy_single_key_fallback(monkeypatch):
    monkeypatch.delenv("SOLAREDGE_API_KEY_1234567", raising=False)
    monkeypatch.setenv("SOLAREDGE_API_KEY", "legacy-key")
    p = provider_for(_binding())
    assert p._api_key == "legacy-key"


def test_account_scoped_provider_uses_registry(monkeypatch):
    """alsoenergy ignores per-binding credentials — the broker owns auth."""
    p = provider_for(_binding(provider="alsoenergy", ext="91008",
                              ref="alsoenergy/main"))
    assert p.provider_name == "alsoenergy"
    assert provider_for(_binding(provider="alsoenergy", ext="91001",
                                 ref="alsoenergy/main")) is p


def test_sync_derives_per_site_ref():
    """build_plan stamps SOLAREDGE_API_KEY_<ext> on explicit solaredge
    bindings that carry no credential_ref of their own."""
    import importlib.util
    import sys
    from pathlib import Path
    if "sync_energy_sources" in sys.modules:
        m = sys.modules["sync_energy_sources"]
    else:
        spec = importlib.util.spec_from_file_location(
            "sync_energy_sources",
            Path(__file__).resolve().parents[2] / "scripts" / "sync_energy_sources.py")
        m = importlib.util.module_from_spec(spec)
        sys.modules["sync_energy_sources"] = m
        spec.loader.exec_module(m)
    _, bindings, _ = m.build_plan(
        [{"id": "s1", "entity_id": "e1", "display_name": "Alpha"}],
        [{"id": "e1", "legal_name": "Alpha LLC", "monitoring_provider": "none"}],
        {"defaults": {"credential_refs": {}},
         "bindings": [{"site": "s1", "provider": "solaredge",
                       "external_site_id": "1234567", "priority": 1,
                       "role": "primary"}]},
    )
    assert bindings[0]["credential_ref"] == "SOLAREDGE_API_KEY_1234567"


def test_config_file_key_is_primary(monkeypatch, tmp_path):
    """config/local/energy-sources.json -> solaredge_api_keys is the primary
    source; a matching env var must not override it."""
    import core.config_loader as cl
    cfg = tmp_path / "energy-sources.json"
    cfg.write_text(json.dumps({"solaredge_api_keys": {"1234567": "cfg-key"}}))
    monkeypatch.setattr(cl, "config_path", lambda name: cfg)
    monkeypatch.setenv("SOLAREDGE_API_KEY_1234567", "env-key")
    p = provider_for(_binding())
    assert p._api_key == "cfg-key"


def test_config_file_key_absent_falls_back_to_env(monkeypatch, tmp_path):
    """No config entry for the site -> the env-var fallback still serves."""
    import core.config_loader as cl
    cfg = tmp_path / "energy-sources.json"
    cfg.write_text(json.dumps({"solaredge_api_keys": {"999": "other-key"}}))
    monkeypatch.setattr(cl, "config_path", lambda name: cfg)
    monkeypatch.setenv("SOLAREDGE_API_KEY_1234567", "env-key")
    p = provider_for(_binding())
    assert p._api_key == "env-key"
